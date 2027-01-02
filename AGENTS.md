# BattMind-Integration agent guide

Instructions for coding agents working in this repository. Follow the existing
implementation and project documentation when this guide does not answer a
question. Do not guess behavior that affects battery planning, stored data, or
Home Assistant configuration.

## Project scope

BattMind is a Home Assistant custom integration installed through HACS. It
calculates battery plans and exposes entities/actions; it does not directly
control an inverter. Users connect the resulting actions to their own
automations or blueprints.

- Integration code: `custom_components/battmind/`
- Tests and shared fixtures: `tests/`
- User and behavior documentation: `docs/` and `README.md`
- Integration metadata: `custom_components/battmind/manifest.json`

## Code map

The module and test map is in `docs/development/code-map.md`; read it before
working in an unfamiliar part of the code. Use it as a guide, not an exhaustive
inventory; check the current files before editing. Prefer the narrowest
relevant module and test file over changing a broad layer for a local behavior
change.

Read the relevant documentation before changing behavior. In particular:

- Planning, energy inputs, and stored prices: `docs/how-it-works.md`
- Individual planning rules: `docs/rules/`
- Action entities for the user's automations: `docs/actions.md`
- Inverter setup: `docs/inverters/`
- What-if simulator: `docs/what-if-simulator.md`
- Setup and options: `docs/getting-started.md`
- Backups, import/export, and migration: `docs/migration.md` and the backup
  section in `README.md`
- Dashboard behavior: `docs/dashboard-analysis.md`
- Examples, troubleshooting, and emoji meanings: `docs/cookbook.md`,
  `docs/faq-troubleshooting.md`, and `docs/emojis.md`

## Important behavior and compatibility

- Treat optimizer and planner changes as financially significant. Preserve
  battery, grid, solar, buy/sell price, charging/discharging loss, and wear
  semantics. Keep decisions explainable in the published plan.
- Preserve the distinction between planning and inverter control. Do not add
  direct device control or assume a particular inverter, entity, tariff, or
  automation.
- Respect Home Assistant timestamps and configured time zones. Avoid naive
  datetime assumptions and test day boundaries, missing/future price data,
  and daylight-saving transitions when relevant.
- Timestamps from other integrations (price rows, the weather forecast, Solcast `period_start`) can carry any
  offset, often UTC. Read them with `to_local_datetime(value, tz)` (`utils/helpers.py`; `price_timestamp()` in
  `prices/base.py` is the same call for price rows): it converts to Home Assistant's time zone (`snapshot.tz`)
  before it drops the offset. A naive timestamp is local time. The providers get the zone through
  `CombinedPriceProvider.update_prices(..., tz)`. A daily weather forecast whose time is midnight in its own offset names a date and keeps it
  (`forecast_day()`); any other time is converted. The repeated hour of the autumn change shares one price key;
  which row wins depends on the provider (Energi Data Service: the last row; Strømligning: the first, its
  distribution tariff the last; Energy Price Forecast: the first). Data stored before the conversion (prices, averages and price hours, the
  weather score of `solar_available_db`) keeps its old hours when the source gave UTC; it is not migrated and
  phases out.
- Money limits are chosen for Danish kroner (the forecast adder, the rounding of prices, profit floors and ties, score
  thresholds, the cap of the price correction). A config entry stores `prices.price_scale` (how many of its units one
  krone is worth, `CURRENCY_PRICE_SCALE` in `const/base.py`); missing means 1.0, so existing entries and every result in
  kroner stay exactly as they were. The flow sets it from the unit of the price sensors (`prices/currency.py`), never
  from Home Assistant's currency setting (EUR by default, also in Denmark). A new money amount per kWh in the code is
  chosen for kroner and read through `price_scale(config)`, `scaled(config, amount)` and `price_decimals(config)`;
  never scale a value the user entered (the wear cost is theirs, in their currency) or the `-1` of the fixed solar sell
  price. A new entry's suggested sell fee and wear cost (both on the `price_fees` page, after the price pages, so the
  user sees the amount that is stored) and the starting values of the two price rise thresholds follow the price
  currency (an import or a restored backup keeps its own). A money field belongs on a page after the price pages. The
  rates are rough and only set the size of a limit, no price is converted between currencies. A price sensor in a subunit (ct, p, GBp, øre …) is refused on the Energi Data Service, Energy Price Forecast, spot forecast and published-price
  pages (`price_sensor_errors()`), and so is a price per MWh from Energi Data Service, Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot,
  Octopus Energy or Nord Pool. Energy Price Forecast converts a
  price per MWh to kWh (`price_unit_divisor()`): its rows in the provider and its recorded history where the history is
  read (`CombinedPriceProvider.price_unit_divisors()`; the unit is the sensor's current one); units are read case-sensitively (`GBp` is not `GBP`), and all price sensors must be in one
  currency (`price_currency_errors()`), so a backup provider with a known unit is never in another currency.
- Preserve compatibility of config-entry options, entity IDs/unique IDs,
  stored data, backups, and migration from the PyScript version. Changes to
  these formats or identifiers require a migration/compatibility path and
  documentation.
- The config-flow suggestions (`flow/detection.py`: battery power sign and
  whether the consumption includes charging/discharging, read from recorder
  history) are the same file as in Cable Juice Planner. Change both together
  and keep `tests/test_detection.py` in sync. What the history cannot decide
  stays unknown and keeps the current value; never turn unknown into a default.
- The config flow pre-fills the solar and battery power sensors from the Energy dashboard (`flow/energy_prefs.py`, the same
  file as in CJP; change both together and keep `tests/test_energy_prefs.py` in sync): `suggested_value` only, on fields
  of the first setup that are empty or at their default; only a sole solar or battery source with an existing `sensor.`
  whose unit passes
  `unit_factor_to_w()` in `flow/detection.py` (W, kW, MW, mW, GW; not kWh, not no unit; deliberately stricter than
  `power_unit_known()`), not used by another entry (`skip_used=True`: one battery per entry). For an inverted or two-sensor
  battery the suggestion is the sensor the Energy dashboard generates for it, which disappears if that Energy configuration
  is changed. The battery sign still comes from the recorder; a PyScript import or a restored backup wins.
  The battery size (`powerwall_battery_size`) is also filled in from the Energy battery's usable capacity (`capacity` or
  `entity_capacity`, rounded down to 0.1 kWh, 0.1–1000 kWh) when the field is empty or at its default; with `skip_used` it
  follows the battery power sensor, and in CJP only together with a battery power suggestion.
- Read the sources of the Energy dashboard only through `energy_dashboard_sources()` in `utils/energy_dashboard.py`: Home
  Assistant 2027.1 stores them in a new format, and the function gives the older one for both. A source of an unknown type is
  never treated as a known one. The module and `tests/test_energy_dashboard.py` are byte-identical with Cable Juice Planner;
  change both together.
- Fields with a `visible` condition (`flow/schema.py` `VISIBLE`) keep their saved value while hidden.
- BattMind reads the option `charger_power_entity_id` of Cable Juice Planner
  config entries to leave their chargers out of the house consumption.
  Renaming or moving that option in Cable Juice Planner needs a matching
  change here. A CJP car with `charger_in_house_meter` explicitly False has
  its charger on its own meter: it is not subtracted (`utils/cjp.py`), but
  it stays in `charger_entity_ids` for the stuck-reading check
  (`include_own_meter=True`). A reload happens when either list changes.
  BattMind never adds such a charger to the house (decided, documented in
  `docs/getting-started.md`): a forecast that is too low when the home
  battery supplies that charger is a known limitation.
- From Cable Juice Planner 2.0 a charger is a config entry of its own (`data.charger_unit`), never a car (`is_cjp_car_entry`, the same
  rule as CJP's `is_car_entry`). Its sensor is `data.entities.charger_power_entity_id`. A car's options hold only the charger it is on
  now (`data.current_charger`, else `default_charger`). The own-meter flag of a charger no enabled car is on comes from
  `data.settings.charger_in_house_meter` (CJP `shared_values()`), never from the options of a car that merely lists it in
  `data.chargers`. BattMind supports both CJP 1.x (the option on the car) and 2.x (the charger entry).
- Main fuse protection (`utils/grid_limit/` rules, `coordinator/grid_limit.py`, sensor `grid_charge_limit`). BattMind never
  controls the inverter: the blueprint follows the limit only while the action is `grid_charging` (`grid_charge_power`, sent
  again when the limit changes and on a start or reload even with repeat 0; 0 or unknown → solar only).
  - Phase readings: A, mA, a power (W on the phase voltage) or an apparent power (VA on the phase voltage). Missing, stale,
    energy-unit, reactive (var) or other units, and calculation errors, give 0, never more.
  - Cuts are immediate. Raises are at most `MAX_RAISE_AMPS` per `RAISE_SECONDS`, and only while the battery uses its
    allowance. The cars' positive share counts at the start only up to `MAX_RAISE_AMPS`.
  - The main fuse's `grid_available_entity_id` and `offgrid_limit` (island operation) are read by Cable Juice Planner and shown by the
    main fuse's own sensors (island status and binary sensor): BattMind does not act on them, and the keys are a contract with CJP
    (`utils/cjp.py` pre-fills them). CJP reads `BattMindSite.values.allocated` (`SiteValues.allocated`: int or None) from the site entry's
    `runtime_data` for its `site_batteries_allocated`: keep that name, type and None-when-unknown.
  - The main fuse is BattMind's own site entry (`data.site`, at most one; `const/site.py`, `flow/site.py`, `utils/site.py`).
    Its options (`utils/site.py`, `protected_site()`, read from the config entry) stay the only source of the limit. Its runtime
    object (`coordinator/site.py`, `BattMindSite`, `entry.runtime_data`) only observes: it reads the phase sensors with the
    pool's `read_phases()` and the batteries from `GridPool`, never feeds the calculation, and owns the sensors of the main
    fuse's own device (`site_available_l1..3`, `site_grid_l1..3`, `site_house_l1..3`, `site_status`, `site_load`, `site_members`, `site_allocated`, `site_cars_allocated`, binary `site_islanded`;
    entity ids `sensor.battmind_<key>`; Cable Juice Planner's site has the same keys; `site_house` here is the meter less the batteries and
    less the cars (CJP's `house_current()` and `allocated_watt()` through `utils/cjp.py`, unavailable without CJP's site or a battery's
    power), `site_allocated` is the batteries' limits there it is its cars' requests, and there is no `off` status in CJP). Island operation is
    only shown (the grid-available sensor's last explicit state, the island limit, the protection on): status `islanded`, the phase values
    unavailable.
    A missing, stale or unreadable phase sensor makes the numbers that need it unavailable and the status `no_measurement`:
    never 0, never the fuse. It works with no battery and with the protection off, and writes only when a shown value changed.
    Do not rename these keys without changing Cable Juice Planner.
    Battery entries hold only `grid_battery_phases` and `grid_min_power`. All batteries are calculated together
    (`GridPool`, `allocate()`): with one battery the result is exactly `next_limit()`, the room is split by charge power,
    and an unknown power never counts as room (one exception: a battery that charges from the grid with a limit at or above
    its least power counts its last power number of at least 0 W for `POWER_HOLD_SECONDS`, for the split and the limits
    others hold, never for a start or a raise). What the meter does not show yet of a start or a raise
    (`LimitState.raised`/`since`) keeps the other batteries' starts and raises back; a limit already held is not cut for it
    (it is cut by what the meter shows, by others' discharge and unused room, not while their start or raise may not show
    in the meter or their power sensor yet, and by its part).
  - While `fuse_protection` is on, Cable Juice Planner reads the site entry's options `fuse_protection`, `fuse_l1..3`,
    `margin`, `voltage` and `phase_l1..3_entity_id` by key and uses them instead of its own (disabled, deleted or off:
    its own). CJP's site options only pre-fill a new BattMind site (`cjp_site_options()`).
  - BattMind calls `hass.data["cable_juice_planner"]["site"].home_battery_share(priority)` on the event loop with the
    site's `home_battery_priority` (`cjp_battery_share()`). Anything other than three finite floats is treated as no share.
  - Do not rename these keys, `data.site` or the method without changing CJP.
  - Cable Juice Planner reads the option `solar_export_limited` of a BattMind entry (not the site entry, not a disabled one) by key
    as the master of its test for solar power the inverter holds back (`battmind_export_limited()` in CJP; **user decision**: BattMind
    is the house part): any entry with it on runs the test (CJP's own setup option of the same name is not shown then and not used, its other conditions still apply; a change takes effect at CJP's next reload: user decision, it is a setup option), all off
    blocks it, any value other than `True` counts as off, and with no such entry (only the site entry, or all disabled) CJP's own
    option decides. Do not rename it without changing CJP.
  - The plan check skips a grid-charging hour without charge as "fuse" only when the limit was 0 for lack of room
    (below_minimum, or limited at 0 with a least charging power of 0) for longer than PLAN_CHECK_MIN_SHARE allows.
    no_measurement and error still count as not followed. The held time is counted on the event loop (held_seconds) and
    reaches the engine through Snapshot.fuse_held.
- Flexible load entries (`data.flexible_load: True`, `CONF_FLEXIBLE_LOAD` in `const/flexible.py`; `utils/flexible/` plans,
  `coordinator/flexible/` runs it; docs in `docs/flexible-load.md`):
  - Cable Juice Planner counts every BattMind entry that is neither the main fuse nor a flexible load as a battery
    (`is_battmind_battery_entry()` in CJP). Keep the key and its value, and change both repositories together.
  - Pick BattMind's home batteries with `is_battery_entry()` (prices, `GridPool`, prefixes, services, backups, CJP readers),
    never with `not is_site_entry()` alone: a new entry type would count as a battery.
  - `plan_flexible()` is pure and CPU-heavy: it runs in the executor, one calculation at a time, with HA's time zone (the only exception is the slot-less placeholder plan, which is cheap and may run on the event loop).
    It plans only on REAL buy prices with the refund and never guesses a missing one (only the part that must run in the known
    prices is planned, status `prices_pending`). A running block keeps its minimum-run lock even when no plan can be made.
  - The run time of a window lives only in the store `battmind.<entry_id>.flexible` (UTC times; not in backups or the debug
    export). It is restored only for the same window instance and a running block only after a short gap; the binary sensor's
    own state is never restored. The store is deleted with the entry and named in the README's removal section.
  - Planned cost and energy (`power_kw`) are computed outside the planner, in real time, from the remaining planned runs.
    They are unknown, never 0, when a price is missing or pending, when the time is outside the window and the window has no
    price yet (`waiting`), when there is no plan, when unpriced real time is left in the window (`insufficient_window`), when a
    planned run is cut by an autumn change until a plan without such a run exists, and between an autumn change and the plan
    made after it (the UTC offset differs from the plan's). With prices known and nothing left to run they are 0.
    The cost unit is the currency of the battery's price-sensor unit (only currencies the integration knows; `kr` is DKK
    unless Home Assistant's currency is a krone), with Home Assistant's currency only when no unit tells it.
  - Known limitation: the planner deliberately counts a priced repeated autumn hour once (one price key, two real hours). It is
    documented in `docs/flexible-load.md`; the sensors `planned_cost` and `planned_energy` count both passes in real time.
  - Timelines and test oracles count real minutes, never wall-clock minutes. Fold is part of a time: `datetime` ignores fold in
    `==`, `<`, subtraction and hashing (naive and `ZoneInfo`-aware alike); only conversion to UTC tells the two passes apart.
    Order and group by real UTC time.
- The integration supports Home Assistant from the `hacs.json` minimum
  version up to the newest release. Use a fallback when a Home Assistant API
  changes. For example, read stored restore states only through
  `management.backup.async_get_stored_state`, because Home Assistant 2026.11
  removed `RestoreStateData.last_states`.
- Data from Home Assistant entities and external price integrations can be
  missing, stale, unavailable, malformed, or non-numeric. Handle these cases
  explicitly and consistently with the existing fail-safe behavior; do not
  silently invent prices or measurements.
- All price handling goes through `CombinedPriceProvider` (`prices/`, built by
  `create_price_provider()`): which price entities to read, the snapshot, the
  recorded price history, the provider priority (`PRICE_PROVIDER_PRIORITY`:
  Strømligning, then Energi Data Service, then the providers of published prices (Octopus Energy, Nord Pool, EPEX Spot, GE-Spot), then Energy Price Forecast,
  then Spot Forecast, Elprisprognos and Wattcast) and the prices themselves. Other
  code calls its methods (the coordinator via `coordinator.price_provider`)
  and never reads price entities, config keys or provider attributes itself.
- Providers are merged on one common price interval, never a fixed one: the
  finest interval all configured providers fit on, which is the greatest
  common divisor of their own intervals, read from each provider's data (60,
  30, 15 or 10 minutes, or any other length that divides an hour; for example
  hourly plus 15 minute gives 15, 30 plus 60 gives 30, 10 plus 15 gives 5).
  A coarser provider's price is repeated over every slot of its own interval,
  and the provider priority applies per slot: the first provider with a real
  price for the slot wins, then forecasts, as before. Never hardcode 15
  minutes and never merge by timestamp alone: an hourly price at :00 next to
  a lower-priority provider's :15, :30 and :45 made the planner see a falsely
  cheap first quarter of every hour and plan only 15 minutes of charging per
  hour. The dashboard plan overview and the charging history still group
  adjacent periods into whole hours or continuous windows (for example
  03:00-03:52). Cable Juice Planner and BattMind share this rule; change both
  together. Tests must cover an hourly and a sub-hourly provider in the same
  hour, three providers with different resolutions, and intervals that have
  no common slot of 15 minutes (10 plus 15).
  A provider's price is never repeated beyond that provider's own interval
  that day (the most common gap between its prices that day): a row the
  provider left out (it drops a price that is not a number) is a gap in the
  combined prices. The next provider fills the slot; the price history only
  fills an hour that has no price at all.
  Hours filled from the price history stay one :00 entry in BattMind (its
  periods per hour are counted from the provider's own prices, so four slots
  would each be given the whole charge power); Cable Juice Planner gives them
  every slot of the grid because it takes capacity from the price intervals.
  Do not sync the two.
- Readers of the combined prices (user decision): the providers have already put every price on the one common
  interval (an hourly price on a 15-minute grid is the same price on four slots), whatever its length. The buy list and
  the sell list are each merged on their own interval, which can differ: read each on its own. Money for energy over
  time is computed per interval of
  that grid: the energy used, charged, discharged or sold in the interval times the price of that interval. Never use
  the price of one interval (the first or the last) for a whole hour. Where only an hourly figure exists (the price
  history and its readers), the hour's price is the average over time of its intervals (`hourly_price_averages()`).
  An hour filled from the price history is one :00 entry: its price is the whole hour's.
  An hour in which an interval lacks a house or battery reading, whose interval prices are gone (yesterday's hours
  measured again), or in which the battery was active in an interval without a price (user decision), is booked as a
  whole at the hour average.
- Keep network and blocking work out of the event loop. Follow the existing
  coordinator/executor lifecycle and ensure workers and resources are cleaned
  up on unload.
- Do not add telemetry, undisclosed external services, credentials, or
  undocumented network endpoints.

## Implementation conventions

- Follow the existing Home Assistant patterns in this integration for config
  entries, coordinators, entities, services, repairs, and lifecycle management.
- Keep changes focused. Prefer extending the existing module responsible for
  the behavior over adding duplicate logic or broad refactors.
- Add or update tests for behavior changes. Prefer deterministic tests using
  the shared fixtures in `tests/conftest.py`; mock Home Assistant entities and
  external integrations rather than relying on a live installation or device.
- Test boundary conditions and failure paths as well as the expected path.
  For asynchronous lifecycle changes, verify setup, unload, and background
  task cleanup.
- Keep user-facing behavior and documentation aligned. Update README/docs when
  configuration, entities, planning behavior, backup formats, or migration
  steps change.
- After every new, changed, or removed feature, review and update the
  README, the relevant `docs/` pages, the automated tests, and the HA-dev
  seed, simulator, and other test data before the task is done. Remove
  outdated references and test data, and check that documentation and test
  data describe the actual behavior.
- Whenever changing dashboard content or behavior, review and update each
  affected "Read more" description so it accurately covers the entities,
  controls, and functions shown beneath it. Check that the descriptions do not
  omit new dashboard content or retain claims about removed content.
- When a HA-dev environment is available, apply and verify dashboard changes
  there as well. For dashboard analysis changes, check that every test
  device/config entry has sufficient representative recorder/history data for
  the analysis entities and time ranges being tested; current entity states
  alone are not enough. If required history is missing, create or update
  dedicated test history and states in HA-dev so the analysis page can render
  and calculate its results. Do not alter live user history. Report any
  missing data that could not safely be added, or if HA-dev is unavailable.
- If changing any file under `custom_components/battmind/texts/` or
  `custom_components/battmind/translations/`, update every supported language
  (`da`, `de`, `en`, `pl`, `uk`, `nl`, `sv`, `nb`, `fr`, `fi`, `es`, and `it`) consistently. Check that keys and
  placeholders match across languages; do not update only Danish or English.
- Read the dashboard template only through `template_text()` (`management/dashboard_build/template.py`). There is one price
  chart for every price integration, `dashboard/price_chart.yaml`, included by a `# @include` line: never a copy per
  integration. At render time its template entity `sensor.price_chart_provider` becomes the buy sensor of the first
  configured provider in priority order, and `@@price_provider@@` that provider's `display_name`
  (`prices/dashboard.py`). A new price integration needs a provider class with a `display_name` and no chart file;
  `dashboard_entities()` maps only its row in the overview status card (Octopus Energy has none). Keep
  `expand_includes()` in sync with Cable Juice Planner.
- File layout (user decision): split a Python file of more than about 500 lines when it has a natural boundary; leave it
  whole when it holds one subject. A split `x.py` becomes the package `x/` whose `__init__.py` re-exports the names used
  elsewhere, so the import path stays; in a package of mixins (`coordinator/`, `flow/`) it gets a module beside it. Use the
  same file names as Cable Juice Planner and Degree Dealer for the same responsibility. `config_flow.py` stays a real file
  (hassfest requires it). Patch a name in a test in the module that looks it up, never on the package: a patch on a
  re-export does nothing. `grid_limit.allocate` and `optimizer.explain` are functions with the name of their module: patch in
  those modules through `importlib.import_module()`.
- When a change takes a Python file (tests included) past about 500 lines, suggest a split to the user: name the new files and
  what goes in each. Do not split it before the user agrees. If it holds one subject and should stay whole, say that instead.
- Do not edit generated/cache files such as `__pycache__`, `.pytest_cache`, or
  `.ruff_cache`.

## Calculations and economic estimates

These rules apply to code, tests, documentation, and the dashboard.

- Follow data and calculations from input to the displayed result; check
  units, timestamps, missing data, fees, losses, and boundary conditions.
- Do not let missing history or unknown prices turn into favourable default
  values. Reject the calculation or use a documented, conservative value.
- Clearly distinguish historical hindsight from a realistic forecast. Do not
  present an optimistic backtest result as expected savings, earnings, or
  payback time.
- The What-if payback of a battery is calculated from the yearly saving before
  wear, because the wear cost is the purchase price per lifetime kWh (user decision).
  `annual_gain` and `payback_years` keep their after-wear meaning, and saved
  results without `annual_wear` stay on the after-wear basis. In the share
  expected in practice the wear scales with the share, and an expected payback
  is flagged when the expected gain after wear is below 0. The payback of more
  solar panels (`solar_comparison`) is calculated from the lower net bill after
  wear, because the price of the panels does not cover the wear of the battery;
  a price of 0 is not entered and gives no payback.
- Add regression tests for bugs found (write the test first and confirm it
  fails without the fix) and for scenarios with missing or incomplete data.
- Use Home Assistant data for validation when an environment is available and
  access is approved. Keep credentials and sensitive data out of code, logs,
  and reports.

## Project notes

Agents record lasting decisions and findings for this repository here (not in
private agent memory). Update or remove a note when it stops being true.

- Window values (`utils/power.py`, `WindowCalculator.short_values`) hold every sensor state until the next row
  (`_hold`). Never draw lines between rows: a sensor writes a row only when its state changes, so lines turned a
  battery power that blinks between 0 and 5 kW into hours of charging. A row that is no finite number ends the hold
  and gives no value (an average counts only known time). The hourly statistics stay linearly interpolated.
  Recorded analysis days and hours carry `flows` (`FLOWS_VERSION`); `analysis_update` checks older days with
  statistics (consumption, battery power, solar and ignored consumers) for every hour of the day and, when charged
  or discharged differ by more than `FLOWS_SCORE_TOLERANCE_KWH`, replaces the sums of energy from the statistics and
  drops the score (it cannot be calculated again); the kept hours of the last two days are corrected per hour. A
  sensor without statistics is never read as 0: its energy stays as recorded. The same job (once per `FLOWS_VERSION`,
  marker `charging_history_flows`) measures the hourly charging history of the last `CHARGING_HISTORY_CORRECT_HOURS`
  hours again from the buffers (`correct_recent_charging_history`): the rules, the buy and sell price (the price lists
  only hold today and later) and the battery price of the hour are kept; hours that were not recorded, have no number
  from every sensor in the buffers, or have the same energy within a tolerance are left alone; an hour with no energy
  is removed; the rules table of the day is made again. Older charging history and `power_values_db` are not
  migrated. Keep `History` in Cable Juice Planner in sync.
- Keep the worker-thread design so calculations never block HA:
  single-thread executor, snapshot -> job result. The what-if simulation is
  the exception: it runs on its own `BattMindEngine` in `_what_if_executor`,
  outside `_job_lock`, so it never holds up planning. An engine has one job at
  a time (`run_job` keeps per-job state on the instance), so never run two jobs
  on one engine from two threads. The what-if engine has empty databases: it
  gets the live round trip loss and measured curves only through the short
  `what_if_live_inputs` job on the worker (`what_if(live=...)`); a what-if
  engine without `live` would silently use empty defaults. Its result is not
  published or saved by the coordinator. `stop_what_ifs()` stops every running
  what-if (`_what_if_stopping`, also one started by the action, which has no
  dashboard job); it runs when the entry unloads and from `_on_ha_stop`,
  because Home Assistant stopping does not unload entries.
- Database fail-safe lives in `management/storage.py` (same code in CJP): every
  save goes through `BattMindStorage.async_save`, which first copies the valid
  current file to `battmind_backups/storage/` (one copy a day, 3 kept; the
  age comes from the newest copy's mtime, so restarts add none), and
  `async_load` moves a corrupt file to `.corrupt.<time>` and restores the newest
  valid copy. Tests: `tests/test_storage_failsafe.py`; `hass_storage` mocks the
  Store, so they place the files on disk themselves.
- `input_boolean.dezito_show_debug_button` in the generated dashboard is the
  user's own toggle for the debug-info badge. It is intentional; do not flag it.
- `docs/` is also published as a website with GitHub Pages (deploy from branch `main`, folder `/docs`: `_config.yml`,
  `_layouts/`, `assets/` and the menu in `_data/navigation.yml`; `docs/development/` is left out). Images are in
  `docs/images/`. A link in a public page never leaves `docs/`: a file outside it gets its full github.com address. A page
  with Jinja (`{{` or `{%`) has `<!-- {% raw %} -->` after its title and `<!-- {% endraw %} -->` at its end. `<details>` has
  `markdown="1"`. A new page goes into the index `docs/README.md` and into the menu. `tests/test_docs_site.py` checks this.
  A heading (not the title) whose emoji has the invisible variation selector U+FE0F has an `<a id="…"></a>` line before it,
  with the anchor without that character, so the same link works on the site and on github.com.
- `docs/ai-setup.md` holds a prompt that users paste into an AI chat to set up BattMind and the battery automation. With
  every change to the code, check that the prompt is still right: its steps, setup fields, defaults, pitfalls, links,
  the blueprint path and the list of blueprint inputs. `tests/test_ai_setup.py` checks the input list, the linked files
  and the blueprint path; the rest is checked by hand.
- README/docs audience: first-time installs, possibly migrating from PyScript. No release notes or "changed since" text about development versions.
  Detailed docs live in `docs/` (English); the README is a short landing page
  that links into it. Anchor links to emoji headings need a leading hyphen
  (`#-buy-to-sell`). `docs/development/` is for contributors and coding
  agents, not for users. `docs/history.md` (the story behind BattMind, with its versions) is an intentional exception to
  the no-release-notes rule (user decision); keep it.
  Keep it up to date: when a change adds or removes something a user would call a milestone (a new feature, a new kind of
  support, a changed foundation), add a short line in the same task under the version it ships in, or under "Next version"
  while the number is not known. Give that heading its number once the version is released. Leave out fixes, refactoring,
  tests and dependency updates. Update the diagram and the figures (commits, releases, size) only for a new minor or major
  version, and take them from git, never from an estimate.
- Releases (`hacs.json` `zip_release`, `.github/workflows/release.yml` and
  `release-notes.yml`, `.github/next_version.py`, `.github/check_version.py`):
  read `docs/development/releases.md` before changing them. Keep
  `next_version.py` and the release-notes prompt in sync with the CJP copies.
  Do not bump `manifest.json` `version` by hand: the release workflow sets it
  in the zip from the tag.
- The hindsight score (`day_score()` in `engine/analysis/score.py`, stored per closed day, published by
  `publishing.py`, explained in `docs/dashboard-analysis.md`) compares the day's plan with a level neutral baseline:
  possible = cost without battery - `optimal_neutral` (the best plan that ends at the start level), saved = possible -
  (actual - optimal). `optimal` is the best plan that nets the same battery energy as the day did (start + stored -
  delivered, by the efficiency model); the measured end level is only a plausibility check (`SCORE_MAX_DRIFT`), so
  standby use and model error are not blamed on the plan. Ignored consumers and CJP chargers, also those on their own
  meter (`own_meter_charger_entity_ids`), are not part of the score: they take the solar surplus first, then the
  battery, and that energy is taken out of the day's solar and discharge and out of what the best plan must net.
  The score is calculated per price interval (user decision): an hour with differing prices is also recorded interval
  by interval (`slots` of the analysis hour). An hour with one price, without a reading or a price for every interval,
  or corrected from the statistics (which drops its `slots`) is scored as one hour. Power limits follow the length of a
  row, and `min_total_profit` and `min_sell_kwh` are split over the rows of an hour. A day of whole hours keeps one plan
  per battery level step and must give the cost it always gave (pinned by a test). A day with shorter rows also gets
  exact full power moves and keeps two plans per step: the cheapest, and the cheapest when the energy above the step
  counts at what it costs to charge (`SCORE_CARRY_PRICE_SHARE`). No single value of that energy both passed the 100 %
  tests and stayed accurate: don't go back to one plan.
  Only measured data is scored: the hourly price is the mean of its price slots and only when every slot is a real
  price (`real_hour_price()`, source `:real`); the battery level comes only from the live state
  (`get_battery_level_or_none(stale_ok=False)`, never the 100 % fail-safe); recorded hours carry `sv`
  (`SCORE_VERSION`) and `gap`. A day with a missing hour, a lost sensor, a price that is not real, an unmeasured level,
  energy that does not add up, the 25-hour day or hours of an older version gets `no_score` with a reason, published
  as `score_missing`. Raise `SCORE_VERSION` whenever the model changes. A score of an older version is then still shown,
  marked as old (🔄), and is not part of the 30 day figure (user decision); it cannot be calculated again, because the
  hours are kept only a day. The attribute `scores` holds every scored day of the last 30 (`ANALYSIS_SCORE_DAYS`, the days of the 30 day
  figure); the dashboard's score table and calendar show all of them (user decision); the table lists the 15 newest days and folds the older ones in a collapsed `<details>` (`score_older`) with a repeated header, so none is left out. `optimal` is capped at `actual`, so tests of the model use
  `optimal_raw`: `tests/test_hindsight_score.py` requires that a best possible plan scores 100 % when the day ends
  higher, ends lower, loses energy in standby, feeds an ignored consumer, or has loads and surpluses smaller than a
  level step. Keep a new case of that kind with any model change.
- Hindsight score rules (user decisions): the best plan keeps to the configured minimum and maximum level; only where the
  battery was measured outside them does that day's range reach what was measured, within 0..100 %, so the day is still
  scored. It may charge and discharge any number of times a day. It never sells under `usage_reserve` as it is when the day
  is scored, while the house may use that energy. Rows of a resting battery (`standby_flows()`) are left out of the day and
  of what the best plan must net; the energy balance, and whether that net fits the range, are judged with them. Saved is
  never more than possible, so no score is over 100 %. Keep the tests for two full cycles in a day and for standby at both
  ends of the range.
- The Reason column (`engine/analysis/reasons.py`, user decisions): it says what happened in the dearest hours, never a
  guess. An hour needs `REASON_MIN_LOSS` (scaled by currency); at most two reasons, at most one from 90 %; "Optimal" only at
  100 % before rounding. "Did not follow" only where the plan check judged the same hour `ok: False` for that action;
  nothing the battery could not do is named (empty, full, unknown level, a solar surplus, unsupported grid charging).
  One run of `hindsight_costs()` per hour of the day is too slow for one job: the work is stored (`analysis_db["why_work"]`,
  with everything `day_score()` used, the efficiency curves included) and done a few runs per hour end the next day. Don't
  replace it by a second, faster optimiser (it was tried: the losses near the limit were not reliable). The action seconds
  are taken once per hour (`plan_check_take()`) at the start of `analysis_hour_end` and stored on the analysis hour.
- Measured capacity (`utils/capacity.py`, `analysis_db["capacity"]`, published as `battery_capacity`) is always measured; the
  figures are two bounds that are never blended: charging (AC kWh per 100 % level) is an upper bound of the usable
  capacity, discharging a lower bound, because the efficiency is not known. Only `battery_size_used()` (`engine/battery.py`)
  lets the plan count on it, and only with the switch `learn_battery_capacity` on (default on) when the status is `below`:
  then min(configured, charging bound rounded down to 0.1 kWh), and a bound under half the configured size is not
  believed; both directions need their runs. With a measured efficiency curve in use it stays the configured size:
  that curve was measured with it, so correcting both would count twice. The charging history keeps kWh; the level a row
  is worth is always calculated from them with the size in use (`current_battery_level_expenses()`, `age_limits()`, the
  history table), never read from the stored `percentage` (only the history table falls back to it for a row without kWh), which is on the scale
  of the last combine. Every
  `measure_efficiency` call (efficiency,
  taper, capacity) and the capacity summary's reference stay on the configured size, so the measuring never feeds on
  itself; the what-if has no measurements and uses the configured or scenario size. The size is in `plan_inputs_hash`.
  Do not add another reader of `analysis_db["capacity"]`; new code uses `battery_size_used()` or `percentage_to_kwh()`.
- With *loss from history*, `get_charging_loss()` uses the analysis page's measurement (`measured_loss_days()` and
  `period_loss()`) once the counted days have charged `LOSS_MEASURE_MIN_CYCLES` battery sizes, else the configured loss
  (user decision). The level change is counted with the efficiency curve or the configured loss, never with the loss in
  use, which would recurse. Malformed days are skipped.
- Push notifications (`management/notifier.py`, option `notify_list` and the `notify_*` categories) only inform. A source reports a
  condition as True (holds), False (explicitly over) or None (not evaluated this time: nothing changes); unknown or missing data
  is never False, and None never sends "resolved" (`notice_ready` too: None is "not clear", e.g. an inconsistent capacity, neither
  ready nor reset). The engine reports with `notice()` / `notice_ready()` in its job result (`JobResult.conditions`, `ready`,
  `summary`), the health checks through `HealthWatcher._push()` (a repair raised or deleted), the coordinator for the start and the
  hour end. A push counts as sent only after a notify service took it; what was sent is kept in the store
  `battmind.<entry_id>.notices` (not in the backup or the debug export). A timer (`PushNotifier.start()`) tries what is pending
  again every minute, so a failed start or a notify service that registers late is retried without a job. Debounce is by duration
  per kind (`DEBOUNCE`), never by a pause between sends, so a "resolved" is never swallowed. What is already ready when the notifier
  first sees it is only noted, never announced. Every problem has one source: the battery level is `battery_level_lost` (also left
  out of the `entities_missing` push), `sensors_unavailable` is only the house consumption and the battery power sensor (not the
  prices, not the solar sensors). The daily summary shows the plan as it is now, never a savings figure. The what-if and replay
  engines never feed the notifier. The PyScript import never turns the push notifications on (`NOT_IMPORTED_OPTIONS`). Keep
  `notify_list` at the top level of the config: the debug export redacts it by that key.
- Live notification (`engine/live_status.py`, `PushNotifier.live_status`, option `notify_live_status`, **on by default: user decision**,
  config flow only): one iPhone Live Activity / Android Live Update for the grid charging or sale window going on. BattMind has no
  plug-in, so the window is the periods in a row with the same action; the engine only reports it (`JobResult.live`, read only when
  `live_known`: a job that did not get to the action says nothing, `None` = no window). It is not a condition: it bypasses `report`
  and its debounce, goes to `notify.mobile_app_*` services of `notify_list` only (a group, Telegram or a notify entity would show
  "clear_notification" as text), is updated in place (same tag) for a new kind, end or 5 points of level or end level, and removed
  (`clear_notification`, no title) when the window is over, a test action of the automation holds the action, the option is off, or
  the calculation keeps failing (`live_status_clear`). Only whether one is on the phone is stored (`live` in the notices store), so it
  can still be removed after a restart; the first window after a restart is sent again. The end level is the plan's forecast
  (charge: the sessions' `battery_level` of the periods in the window added as they are; sale: their `kwh` converted, never under the
  floor; the plan already holds only what is left of the period going on, so nothing is scaled again); a period without a figure or no
  fresh level means no end level, never a guess; a window ends at the first gap (15-minute periods that are not next to each other
  are separate windows) and a sale window at midnight; the notifier leaves what is on the phone alone until the first plan after a
  start or reload has reported (`_NOT_KNOWN`), unless the option is off or no phone is chosen; a window that cannot be worked out
  removes the old one; no money figure is shown
  (the currency and the profit are not known here). Not tried on a real phone.
- `updated`/`valid_until` on the action sensor are stamped only as the last step of a successful `charge_if_needed`
  (never in its except path or in `automation_test_settle()`). The blueprint's fail-safe never lifts `battery_stopped`,
  with one exception (user decision): when BattMind is not loaded after a Home Assistant start (the sensor stays
  `unavailable` or missing for the wait), it runs normal operation, also over a stop, because what was sent is unknown.
  Only a real start counts, never `automation_reloaded` (user decision: saving any automation fires it). It must not
  react to `unknown` there: BattMind is loaded then and decides itself. It has no time_pattern watchdog on purpose: only
  the running automation knows what was sent once the sensor is unavailable. After the fail-safe has run normal
  operation, the run stays until BattMind has an action again and follows the car: it runs the EV action or normal
  operation when that choice changes (30 s). Don't let the `ev` triggers through the conditions instead: on a running
  Home Assistant they could lift a temperature stop. The loop keeps no variable over its rounds (`repeat.index`). The
  blueprint's `min_version` is the `hacs.json` minimum: the loop was not checked with the older script variable rules.
  It waits with a `wait_template`, not a template trigger: a trigger never fires for a change that came while the
  commands were still being sent.
- With a repeat interval of 0, a start or reload resumes watching a forced mode only when no run is alive
  (`this.attributes.current == 0`). It sends nothing in that first round unless the action is already stale, except grid
  charging with the main fuse limit (it sends the limit at once), and never lifts `battery_stopped`.
- Failing calculation (user decision): after 2 failures in a row a forced mode (`CONTROLLABLE_ACTIONS`) becomes
  `discharge_allowed`, or `battery_stopped` when the temperature is unsafe or unknown (`end_forced_action()`).
  `battery_stopped` and a published automation test hold are left alone; releasing a storm hold this way is accepted.
  This path never calls `stamp_action()`.
- Forced mode when a restart or missing data gets in the way (implementation, not user decisions): Until a calculation
  has succeeded after a start or reload, the forced mode is the one last published (`engine.restored_action`, kept by
  `management/action_store.py` in its own store `.action`, outside `DB_NAMES`, backups and the debug export). A forced
  mode is stored before the sensor shows it, any other action only once the sensor shows it (`_sensor_shows()`: a job
  still running at unload or stop publishes to nobody). It only says what to end: never publish it again, and don't
  restore the action sensor's state (the blueprint would send the old action again). A start that fails before the
  calculations are scheduled ends it at once (`end_action_after_failed_start()`). When the integration is not loaded at
  all, only that start fail-safe of the blueprint ends it. Data that can't be collected for `charge_if_needed` counts as
  a failed calculation: `async_run_job` runs `calculation_failed()` (the same code as the except path of
  `charge_if_needed`) on a minimal snapshot of states, units and time (`_failure_snapshot()`), then raises the error as
  before. A failed weather forecast is only a missing forecast. Without a stored action (the first start after the
  update, or an unreadable store) the newest real state of the action sensor in the recorder is used
  (`async_recorded_action()`); without that nothing is known and nothing is ended. A stop published by the automation
  test is stored with `test` (`JobResult.held`) and after a restart ended like a forced mode, through the temperature
  check; a real stop never is. "A published test hold is left alone" is about the hold of the running session. Data that
  can't be collected never requests a reload: it can't bring the data back, and a start that fails on it would leave
  BattMind stopped.
- `power_values_db` and `solar_available_db` keep one row per date and clock hour, so a retried `hour_end` replaces its
  own row (in the repeated autumn hour the second replaces the first). The solar kWh sensor counts each hour once
  (`_solar_kwh_hour`), also when every `hour_end` attempt fails.
- Naive clock hours are read as local time with fold 0: a repeated autumn hour is two real hours behind one clock key, and a
  missing spring hour has no value. Known limitations are locked in `tests/test_dst_regression.py`; fixing one changes the
  economics and needs an explicit decision.
- Consumption forecast by weekday (user decisions): the three forecast types stay; the rows of an hour are those of the
  same weekday once at least `WEEKDAY_MIN_DAYS` (4) of them have a number, else every day's (`weekday_rows()` in
  `utils/consumption_history.py`, byte-identical with Cable Juice Planner, with `tests/test_consumption_history.py`). Every
  reader of the consumption history for a forecast goes through it: the plan (`consumption_forecast_values()`, also for
  reserve and storm), the 48 hour correction (each past hour against its own weekday) and the solar surplus
  (`get_solar_kwh_forecast()`) and the pure-forecast backtest of the analysis. The learning gate (`consumption_days_known()`) still counts every day. The history default
  is 56 days; options version 2 (entry minor version, `"options_version"` of a backup, `upgrade_options()` in
  `const/config.py`) turns a stored 15 (the old default) into 56 for an entry, an older backup and the PyScript import; a
  value set after that is never changed. An export writes the options in that form (`upgrade_options(entry.options,
  entry.minor_version)`), also for an entry not migrated yet. The trend forecast of an hour's consumption is never below
  0 (over 4 weekday rows a falling trend can point there: more to sell, less reserve).
- The 48 hour consumption correction is the sum of the measured consumption over the sum of the forecasts of the same hours
  (`consumption_correction_factor()` in `engine/planner/planner.py`), kept between 0.5 and 3.0 (user decision). It is not a
  mean of the hours' own ratios: one hour with a small forecast would pull every hour of the plan up. A pair that is not
  finite is left out; without a pair the factor is 1.0. The display-only all-days line on the dashboard uses the same function.
- The pure-forecast backtest (`utils/forecast_metrics.py`, stored as `analysis_db["forecast_backtest"]`) is display-only: it
  never feeds the plan, the forecast type or `auto_forecast_type`. It runs once a day at the end of an hour on the worker
  thread. A target uses only rows of strictly earlier dates, selected by `weekday_rows()`, and needs 7 earlier rows and both
  naive rows (same hour yesterday, same weekday last week); otherwise it is skipped for every type. Skill is None below 30
  targets or when the naive MAE is 0. The module is stdlib-only and byte-identical with Cable Juice Planner; change both files
  together (`tests/test_forecast_metrics.py` loads it by file path).
- The power axis of the efficiency chart on the analysis page ends at `efficiency_curves.max_power` (user decision): the
  highest of *Max charging power*, *Max discharging power* and every measured step, never a configured curve point above
  them. The chart sits in a `battmind-template-card` that puts it into the generators and the axis formatters (no
  JavaScript template strings there: the template card resolves every `${...}`); 10 kW when it is not published.
- The base load (`utils/base_load.py`, attribute `base_load` of the analysis
  sensor) is display only; the plan never uses it. It is the median over the
  last 14 nights (at least 5) of the mean of each night's 3 lowest hours
  between 0 and 6, from the rows `learned_rows()` gives (no holiday hours, no
  stuck meter, but the nights of a habitually steady one). Hours at 0 W or
  below and hours with more than 500 W taken off the meter are left out. The
  cost is the unweighted mean buy price of the last 30 days (at least 168
  priced hours). Unknown is None with a text, never 0.

### Dashboard cards (bundled frontend)
- The dashboard uses the integration's own cards in `custom_components/<domain>/frontend/<prefix>-cards.js`
  (`battmind-cards.js` / `cjp-cards.js`, `battmind-*` / `cjp-*` elements). They ship inside the integration and
  are loaded with `frontend.add_extra_js_url`; never publish them as a separate HACS/marketplace card and never write
  Lovelace resources (user decision).
- BattMind and Cable Juice Planner each have their own cards file and develop it independently (user decision): a change
  to one is not made in the other. Inside each file, `/* ---- general ---- */` marks the general card code and
  `/* ---- integration ---- */` the integration's own parts; no integration name may appear in a general region
  (`tests/test_frontend_cards.py`).
- The overview has no separate card for `sensor.<prefix>_current_charging_rule`: the status card sits in its place
  and the charging history (`sensor.<prefix>_charging_history`) where the status section was (user decision).
- The overview has a Read more only where it had one before the port (BattMind's overview has none, and no Status
  heading). Headings have two levels in both dashboards: a group heading is `heading_style: title`, every section
  heading `heading_style: subtitle` (user decisions).
- The debug tab (effects and states with demo data) is added only when `input_boolean.dezito_show_debug_button`
  exists; its content shows while the boolean is on. Its texts (effect labels, demo view, demo entity names) may be
  Danish only; every other in-card text comes in every dashboard language.
- The generated dashboard uses only the integration's own cards and Home Assistant's built-in cards and badges:
  no third-party cards (Mushroom, Timer Bar, card-mod, ApexCharts, Config Template) and no `card_mod` styling
  (user decision).
- Flexible load entries are shown in the settings view of the home battery they take prices from (`battery_entry_id`), in
  their own group *Flexible loads*: two cards per set-up flexible load with a run-now entity, a tappable entities card and
  a markdown card (next run as start-end, status, window, hours); the group is absent when there is none. The cards' ids
  come from the entity registry by unique id `<entry_id>_<key>`, never from an entity id, and are inserted after the
  prefix swap. The dashboard file is written again when a flexible load is set up, unloaded, renamed or disabled
  (`async_refresh_flexible_dashboards`), in the executor, without reloading the battery.
- The battery's overview (`attributes.overview`) has a short *Flexible loads* section. It is built on the event loop
  from the entities' states: the worker writes only a marker, and `SIGNAL_FLEXIBLE_OVERVIEW` makes the loop write the
  section again. The worker never reads Home Assistant, and the marker never reaches `last_overview` or the history.
  `next_start` and `next_end` of a flexible load come from one `next_run()` call, in real time. `next_cost` and
  `next_cost_unit` on the `next_start` sensor are the cost of that same run; the overview line and the dashboard card
  read them together and show a cost only when both are known (never 0). The section follows the other overview titles:
  `<center>`, `## 🔌 title ##`, the list, `</center>`, `***`.
- Every flexible load has a *Planning* switch (`planning` in its flexible store; missing or not `False` means on; not in
  a backup or the debug export). Off means paused: no plan and no run, `run_now` off, next start and end and planned
  cost and energy unknown (never 0), status `paused`, and a paused load restores no running block. A change of the switch
  raises a generation, so a calculation that was running is never shown; `planning` is saved even when the settings are
  invalid. Pausing during a run ends it, and the run after the pause is a new start (it counts against the starts).
- `tests/test_frontend_js.py` runs the JavaScript tests (Node, or `CARDS_JS_RUNTIME`). Run it before finishing a change
  to the cards.
- Details: `docs/development/dashboard-cards.md`.

### HACS default-catalog review

Points a HACS reviewer raised; check every change against them.

- Never write the user's own configuration (`automations.yaml`,
  `scripts.yaml`, `configuration.yaml`, packages or any other YAML the user
  edits), not at startup and not from a repair fix flow, even atomically: one
  bad dump costs the user their automations. When a bundled blueprint input
  changes shape, keep the blueprint backward compatible (e.g. accept a single
  entity as well as a list) and, if the user has to act, raise a repair that
  tells them what to do in the editor. Reading the configuration is fine, in
  the executor. To read a blueprint automation's inputs, read
  `automations.yaml` (the file the UI editor edits): the automation entity's
  `raw_config` is the substituted configuration, without `use_blueprint`.
  Writing the integration's own files is fine: its `.storage` data, its
  backup/debug folders, and a bundled blueprint under
  `blueprints/automation/<domain>/` only when it is missing or the user
  confirmed the update repair.
- Services that replace or delete stored data, or change config entries or
  options (`import_data`, and any similar new service), must be registered
  with `homeassistant.helpers.service.async_register_admin_service`, not
  `hass.services.async_register`. Cover it with a test that calls the service
  with `Context(user_id=hass_read_only_user.id)` and expects `Unauthorized`.
- Admin only: the services `export_data`, `export_debug`, `debug_info`, `recalc_charging_history_today` and
  `import_data`, and the buttons export data, export debug info and reset dashboard (user decision). The buttons check
  the user themselves (`_AdminButton`), because `button.press` is not admin checked; test them with a normal user, as
  Home Assistant already refuses a read only one. Calls without a user (automations) are allowed.
  `enforce_planning`, `what_if` and `hold_battery` are open to every user.
- Check the integration in ha-dev, not only in tests, and read
  `home-assistant.log` for `Detected blocking call` and errors from the
  integration. Tests that fake Home Assistant objects (`SimpleNamespace`,
  mocks) must match what Home Assistant really holds; prefer real files and
  real components.
- README and `docs/getting-started.md`: the repository is in (or submitted to)
  the HACS default catalog, so the install steps lead with searching for the
  integration in HACS. Adding it as a custom repository is only a fallback
  after the steps.

### Home Assistant quality scale

Follow the [Integration Quality Scale rules](https://contributors.home-assistant.io/core/quality-scale/rules/)
where they fit a calculated integration, and
[Permissions](https://contributors.home-assistant.io/core/internals/permissions/) for actions. Keep these in
place and extend them to new code:

- Actions are registered in `async_setup` (action-setup); see the admin rule
  above.
- Errors from actions are `ServiceValidationError` / `HomeAssistantError`
  with `translation_domain=DOMAIN` and a `translation_key` from the
  `exceptions` section of `strings.json` (exception-translations), added in
  every language. No free-text messages; `_validation_error()` in
  `__init__.py` passes on a translated error and wraps anything else in
  `action_failed`.
- Every entity platform module sets `PARALLEL_UPDATES = 0`
  (parallel-updates); new platforms too.
- `diagnostics.py` returns the debug export data without the databases,
  anonymised by the same `Redactor` (diagnostics). New data in the debug
  export goes through the redactor.
- The README "Removal" section (docs-removal-instructions) lists what is left
  behind; update it when the integration writes new files or folders.
- Blocking I/O (listing, globbing, reading files) runs in the executor. A
  plain function given to `async_at_started`, a listener or `HassJob` runs in
  a thread: mark it `@callback` or make it `async`.
- Not applicable: discovery, reauthentication and connection tests (no device
  or external account).

### PyScript import

Many users still run the PyScript version, so the import must keep working and
stay easy: the config flow finds legacy files (`find_legacy_sources`,
`load_legacy_config` in `management/storage.py`, `options_from_legacy` in
`flow/schema.py`). Covered by `test_import_legacy_pyscript_config` in
`tests/test_config_flow.py`.

### Planner and optimiser rules (design requirements)

Keep these invariants when touching any planner rule:

- Solar surplus has first priority: grid charging may not use charge rate that
  solar uses in that hour, nor battery room that solar fills later
  (`grid_headroom_kwh`: highest level from the charge hour until the battery
  hits min). Solar first is soft when a price is known: grid may push solar
  out if that solar is sold for more than the grid kWh costs.
- `solar_prediction_db["total"]` is solar SURPLUS (production minus house
  consumption), so there is no battery consumption in hours with surplus.
- `min_profit_per_kwh` applies to discharging: every kWh out of the battery
  (used or sold). Charge rules check it on the later use/sale of the charged
  kWh; `negative_price_planner` (no discharge) only needs 0.01. `min_total_profit`
  and `min_sell_kwh` apply only to sales to the grid (decided with the user),
  never to charging or self consumption. Exception:
  `force_powerwall_max_hours_old_discharge` uses old energy even without
  profit, but only sells it when selling beats using it. In the optimiser,
  `min_profit_per_kwh` is a cost per delivered kWh and `min_total_profit` a
  fixed cost per force discharge hour.
- Charging loss is round trip: 1 kWh out costs price/(1-loss)
  (`calc_battery_loss_cost`), split evenly: grid kWh × sqrt(1-loss) into the
  battery, used/sold kWh ÷ sqrt(1-loss) out (`battery_efficiency()`).
- `most_profit` pairs a sale with the cheapest usage hours in the same
  discharge period (no full battery in between).
- The battery never charges and discharges in the same hour (execution
  priority: grid charge > force discharge > discharge).
- `use_midnight_battery_level` with the optimiser: each day of
  `days_to_predict` is optimised on its own (`optimize_per_day()`, max 24 h,
  ends at midnight, next day starts at the previous day's end level).
  Horizons follow `days_to_predict`, not fixed day/day+1 windows.
- Switch `optimizer_control` (default on): `apply_optimizer_plan()` replaces
  the rule plan with the DP's actions; rules still run for comparison and are
  the fallback if the optimiser fails. `explain()` maps every optimised action
  to its matching rule; rule switches are permissions (`RULE_SWITCHES`,
  `optimize_with_rules` forbids the action and re-optimises, up to `MAX_ROUNDS` = 40
  rounds: a forbidden action moves to the next best hour, so a long stretch needs
  one round per hour, 25 were seen. A plan that is not `converged` after the rounds
  still has actions of switched off rules: `shadow_plan()` then returns None, the
  rules control the battery and `optimizer_shadow["converged"]` is False. Never use
  a result of `optimize_with_rules` without checking `converged`). A held-back hour
  with a later, more expensive use belongs only to
  `prioritize_discharge_hours_by_energy_cost`, one without such an hour only to
  `only_discharge_on_profit` (decided with the user: switching one discharge
  switch off must change the plan on its own). The optimiser is
  always calculated.
- Unsupported battery actions (option `unsupported_actions`, page
  `battery_actions`, `CONTROLLABLE_ACTIONS` / `ACTION_SWITCHES` in
  `const/base.py`): the optimiser never chooses them (`OptimizerConfig.unsupported`),
  `enabled()` turns their rules off, and `supported_action()` maps a leftover
  action in `charge_if_needed()` and the rule plan. The switches stay available
  and keep their value (an unavailable entity is restored as `unavailable`, so
  the value would be lost); they only get the attribute `unsupported_action`.
  The generated dashboard hides them (`unsupported_entities()` in
  `management/dashboard_build/`, plus `_ACTION_SETTINGS` for settings only
  those rules use); `_prune` then drops dangling dividers and a heading left
  with only its *Read more*.
  A new rule that needs an action must be added to `ACTION_SWITCHES`.
- Rule switches default on (except `use_midnight_battery_level`);
  `powerwall_max_hours_old` default 48, from 12 to 72 h (a shorter limit makes no sense; the number entity
  clamps old stored/imported values on restore). The max-age rule checks every planned day: its `old_keys`
  filter is exact per day, so there is no "days old" skip.
- Decided with the user:
  - `most_profit` checks `min_total_profit` against the profit shown in the plan (sell price − battery kWh cost
    incl. loss and wear), like `sell_excess` and Buy to sell. The max-age sale (`force_powerwall_max_hours_old_discharge`)
    still compares with using the energy (the cost of old energy is sunk): do not "fix" that to the shown profit.
  - The forecast adder (`PRICE_ADDER_DAY_BETWEEN_DIVIDER`) makes a forecast sale worth less: it is subtracted from a
    forecast SELL price, and added with a fixed solar sell price (`sell_adder_sign()` in `prices/base.py`, also in
    `Pricing._database_prices`). A forecast buy price is raised.
  - The 80 % margin of `optimize_solar_charging` (`margin_delta` of `_optimize_solar_blocking`) counts only the sun:
    a grid charge after the first blockable hour does not refill the battery in that test.
  - `usage_reserve` holds for every selling rule, incl. `grid_charge_to_sell`: it is skipped for a sale hour whose
    planned end level (without the pair) is under max(level_min, reserve), because charge and sale cancel each
    other. Stricter than the optimiser, which may export part of a charge above the reserve.
  - `sell_excess_kwh_available` checks each sale against the sales it placed in the same pass and the sales already in
    the plan up to the lowest point (`usable_until_sold`): the flow is not recalculated inside a rule, and the dearest
    periods are placed first.
  - Planned grid charging never exceeds the charge power: kWh left in an hour are rounded DOWN (`_floor_kwh()` in
    `charge_rules.py`, 0.01 kWh), and with 15 min prices each price period takes `max_kwh_charging / periods`
    (`charge_periods_in_hour()`), so the periods of an hour together stay within the hour. The level forecast
    (`charging_flow.py`) and the Before the sun rule add up every charge session of the hour, not only the one
    that starts on the hour.
  - A recalculation of the level forecast from a later hour (`reset_hour=True`, e.g. `add_charging_to_days`) continues
    from the end of the hour before; only the first hour of the plan (the hour now, midnight of a later day) starts at
    the level now or at the end of the day before. A test that only held with the old reset changes its scenario, not
    the flow.
  - A price that is not a finite number (`is_number()` in `prices/base.py`) never reaches the plan: the providers
    skip such rows, tariffs that are NaN/inf give a NaN sell price (not zero tariffs, which would be a too high
    sell price) and `CombinedPriceProvider._combine()` drops every non-finite price, so the slot gets the next
    provider's price, an hour with no price at all is filled from the price history, else it has none.
  - `optimize_with_rules()` accepts a plan when the max-age limits come back to a set it has seen (they can flip between
    two plans for ever): every plan keeps the max. age exactly, only forbidden actions of switched off rules make it
    "not converged". Do not count a limit cycle as not converged: that sends users with a charging history to the rules.
  - The rule path of Max. age (`force_powerwall_max_hours_old_discharge()`) marks an hour only while old energy is
    left: old kWh of an hour = what has become older than the limit by then (`ctx.old_energy["parcels"]`) minus what
    the battery has delivered since the plan starts (`ctx.old_energy["delivered"]`, the oldest kWh leave first, house
    use only in hours without solar surplus). It carries from day to day. Unknown-age energy is not tracked by the rule's
    count. In the age model it is never old and counts as fresh, so it is used up last: the old kWh of the history leave
    first (`_unaged_left()` in `engine/optimizer/rules.py`). Do not "fix" this to a true FIFO where unknown-age energy leaves first:
    that would put the old energy behind it and force the whole battery out before the rule reaches it.
  - A sale hour is a discharge hour: after all rules `future_charging()` calls `allow_discharge()` for every hour in
    `force_discharge_timestamps`, which drops a hold (Profit only / Prioritise / Maximise profit) in that hour and lists
    it in `discharge_timestamps`. `allow_discharge()` works on the hour of the timestamp (15 min price periods): a charge
    session in any period of the hour keeps it from changing anything.
  - With a reserve for the house (`usage_reserve` above the minimum level) the sale rules leave hours alone that another
    rule holds back (`sale_blocked_by_hold()` in `support.py`): the level forecast has no house use in a held hour, so a
    sale there ended under the reserve once the hold was dropped. Without a reserve the sale wins over the hold (the
    rule above). In a held hour `grid_charge_to_sell` shows only the exported part of the rate (rate minus house use)
    as the sale; the pair itself is sized as before.
  - `explain()` labels a charge *Negative prices* only when buy / efficiency² + wear <= -0.01 (the rule's own limit,
    `NEGATIVE_PRICE_MARGIN`), not for every price <= 0: that label decides which switches allow the charge.
  - A battery level of NaN/infinity (state "nan"/"inf", also in the recorded buffer) is handled like an unavailable
    sensor in `get_battery_level()`: the last recorded number if the sensor stopped giving numbers less than
    `BATTERY_LEVEL_MAX_AGE` (2 hours) ago (measured from the first row after that number, so a level that never
    changed still counts), else 100 % with a warning (the existing fail-safe; it used to stop the job with an
    OverflowError). The battery temperature already stops the battery for NaN/inf.
  - `force_discharge` needs `get_battery_level_or_none()` (a real number, at most 2 hours old), never the 100 %
    fail-safe. The plan itself still counts on 100 %.
  - The planned-hours attributes never announce an unsupported action: with `force_solar_only_charging` unsupported its
    list is empty and the leftover hours are in `discharge_timestamps` (what `supported_action()` runs instead).
  - An hour that gets a charge session loses its hold (`add_charging_session_to_day()`): Profit only / Prioritise hold
    hours before the charge rules plan their charges.
  - `discharge_before_solar` means before the sun has filled the battery (decided with the user): the optimiser's
    `explain()` labels a sale 🌄 whenever the sun fills the battery to max later (≤ 24 h, no charge between), also in
    an hour after sunrise. The rule path (`discharge_before_solar()` in `discharge_rules.py`) uses the same definition:
    it scans into the next planned day when needed and only accepts a solar refill within 24 hours with no grid charge
    in between. It budgets only future solar that would otherwise be pushed out in the same continuous solar block,
    before the 24-hour limit or the next grid charge; a later separate solar period does not count. It does not count
    house use in a solar-surplus hour as a benefit. A sale in a solar hour disables
    solar charging in that hour; the remaining later solar must still be enough to refill the sold energy.
  - The `profit` of a sale in the optimised plan is after the cost of the kWh in the battery (incl. loss and wear),
    like the rules' (`optimal_battery_kwh_cost()`: the running average price over the optimal plan's own charges),
    not the sell revenue.
  - The end value of the energy left in the battery lets the optimisation charge for use after the period; this is
    documented in `docs/rules/optimizer.md`, not changed. `optimizer_shadow["requirements"]` holds the profit
    requirements (steering figure, not money) of the optimal plan, the rules and self consumption, calculated the
    same way by `requirement_cost()`; the overview shows the one of the plan that controls the battery.
- With `force_powerwall_max_hours_old_discharge` on, the plan never holds
  (`force_solar_only_charging` with consumption) energy older than
  `powerwall_max_hours_old`, with the optimiser or the rules in control. Age is
  FIFO: the history (`battery_expenses`, walked newest first up to the battery
  level in `FutureOptimizer.age_limits()`, so the what-if replay gets it too),
  then the kWh the plan charges (fresh when charged). Unknown-age energy is never
  old. The optimiser enforces it exactly in `optimize()`'s forward pass and gives
  the DP `OptimizerHour.old_above`; the rule plan is fixed by `enforce_max_age()`
  in `shadow_plan()` and `apply_max_age_to_rules()` (the optimiser off). Sales are
  not restricted by it.
- The shadow plan simulates rule hours with the planned kWh and respects
  `exclude_sell_hours`.
- Partial charge hours are real: the battery level is in `plan_inputs_hash`,
  so every cron interval replans from the new level. The optimiser models
  this with grid fractions 25/50/75/100 %.
- `step_hour()` reads the efficiency curves at the power of the part of the hour
  that is left (kWh ÷ `fraction`); every kWh in `OptimizerHour` for the current
  hour is for the minutes left.
- A fixed solar sell price (`production_price` != -1) is a settlement
  agreement: a sold kWh is worth fixed price − the hour's raw sell price and
  can be negative. Use `sell_value()` (`engine/pricing.py`) everywhere; keep
  price data and DBs raw and convert at use, never clamp at 0.
- The test harness has no sell entity (sell = buy price); use the
  `solar_engine()` helper in `tests/engine_helpers.py` for realistic scenarios.
- The sun sentence of the overview (`_solar_day_lines` in `engine/planner/overview.py`, today and tomorrow, below the solar
  surplus table) is text only and reads the plan's own figures: `solar_kwh_prediction` (only when all 24 hours are really known: `solar_known_hours` == 24, not just `len` == 24) and
  `battery_level_flow`. The level at the start of an hour is the end level of the hour before (`_solar_day_start_level`),
  never the first element of the hour's list: the planner writes `[max, 0.0]` for the hour that hits the maximum. The text
  never says where the surplus that does not fit goes (it may be sold, charged into a Cable Juice Planner car, or curtailed),
  and never claims the battery is filled later when solar charging is held back (the whole period optimisation holds it back
  without that). In tests the solar sensor is set after the plan: configured from the start, the planner overwrites a
  test's `solar_prediction_db` from the empty history.
- Periodic full charge (number `full_charge_recommended`, sensor `last_full_charge`; engine in `engine/full_charge.py`):
  - The battery counts as full at `powerwall_battery_level_max - FULL_CHARGE_MARGIN` (`const/base.py`). The same
    margin is used for detection and for the rules' and the optimiser's "reached full" check.
  - Register only from real battery level samples, never from the 100 % fail-safe value of `get_battery_level()`,
    and with no hold time (the plan often discharges right after reaching max). After a restart with a stored
    time, the first sample is only a baseline; a stored time in the future is dropped. An unknown last full
    charge (nothing stored, nothing in the history) counts as a day overdue, never as just charged.
  - No requirement is built while grid charging is unsupported (the rule counts as off and the dashboard hides
    the number and the sensor). `full_charge_planner` has no switch and is never forbidden in
    `optimize_with_rules`.
  - The optimiser requirement is optional: `full_deadline=None` must give an identical plan. It must never make
    the DP infeasible: `_full_charge_layer()` counts as full only at `full_level + step/2` (capped at
    `level_max`). If the forward pass misses, the plan without the requirement is returned, with `full_reached`
    and `full_dropped` checked against that plan; the failed plan is kept in `full_missed` so
    `optimize_with_rules` still learns the max-age limits from it.
  - `_full_charge_layer()` copies the storm floor penalty and `min_total_profit` from the main DP loop in
    `optimize()`: keep them in sync.
  - Only the run of rising hours into the first full hour is labelled `full_charge_planner`; earlier charges keep
    their own rule's label and can be forbidden. The rule path's top-up may be smaller than the minimum charge
    (`add_to_charge_hours` checks the hour's capacity, not the amount) but never pushes out solar or exceeds the
    charge power.
  - Replay and what-if keep the full charge off (`ReplayInputs.full_charge_status`) and never read the live
    `last_full_charge`.

- The storm warning (`engine/storm.py` pure rules, `engine/storm_warning.py` engine part) keeps a battery level per hour
  (`OptimizerHour.floor`). The shortfall penalty is steering only, like `min_profit_per_kwh`: never in costs, totals,
  `breakdown` or `requirement_cost`. Nothing is sold under the level: `step_hour` caps the export, and
  `enforce_storm_floor()` makes the rules' plan list only what may be sold (the plan is what runs, a sale runs at full
  rate until the next replan, and `charge_if_needed` also stops export under `storm_floor_now()`). A charge or hold
  that the plan needs for the storm is labelled `STORM_RULE`: it belongs to no rule switch and `optimize_with_rules()`
  never forbids it (the label covers the whole hour, also energy beyond the need: a known limitation). The storm level
  goes before max. age only where the storm needs the energy (`floor_ahead`, `storm_holds()`). The rules' fix is
  computed before the optimiser runs, so it also holds when the optimiser fails (`apply_storm_to_rules()`). The warning
  entity is deliberately not in `configured_entities` (an unavailable warning must not hold up startup), and the
  snapshot keeps only the attributes the plan reads. A forecast of 0 kWh or a missing hour is "not complete"
  (`need_complete`), never a favourable default. Warning statuses never use the string `unavailable` (Home Assistant's
  own state): it is `entity_unavailable`. Without the option no sensor, number or dashboard section exists
  (`remove_entity()` clears old ones).

- The reserve for the house can grow with the consumption forecast's error (switch `forecast_error_reserve`, off by default;
  `engine/reserve.py`; user decisions). It only holds back sales, like `usage_reserve`: it never makes the plan buy power to fill it.
  It covers the next 12 hours from now of forecast house use that the sun does not cover, times the storm warning's buffer
  (`forecast_buffer()`; an unknown error is the minimum, never none). One level holds for the whole plan, made in
  `reserve_setup()` before the rules run. Every reader of the reserve in the plan and in what the battery runs asks
  `usage_reserve_level()`; a test pins that only `reserve.py`, `replay.py`, `recording.py` and `reasons.py` read
  `number("usage_reserve")`. The score and the what-if keep the user's own number. With the switch off the plan, the hash and the
  attributes are as before; the attribute `usage_reserve` is emptied once when the extra reserve ends.

- The solar forecast can be corrected with the production that was measured (switch `solar_forecast_correction`, on by default;
  `engine/solar_correction.py`, rules in `utils/solar_correction.py`; user decisions). The measuring always runs at every hour end;
  the switch only decides if the plan counts on it. The raw forecast of the next hour is stored at the end of the hour before and
  paired with the measured production: the factor is never applied to what is stored, to the weather history (`solar_available_db`),
  to `solar_check` or to the dashboard's own chart.
  By default only an hour whose solar sensor was lost is left out. A system that limits its export says so in the setup
  (option `solar_export_limited`, `solar.export_limited`, off by default; user decision). Every hour is stored with `limit`,
  whatever the option says: `full` (the full level was reached in part of the hour), `blocked` (`blocked_solar_charge`,
  `battery_stopped` or `force_discharge` was published) or `unknown` (no level readings, actions known for under 90 % of the
  hour, an automation test, a malformed row). Only with the option set are those hours left out; unknown never counts as
  "the sun could be taken". Hours stored without the field count. Not caught: curtailment at full charge power, a cap that
  bites before the battery is full, negative prices cut off by anything other than BattMind's export stop (its hours
  are always left out, see "Values for other consumers").
  The factor is the
  measured over the forecast kWh of the last 14 days, between 0.25 and 1.5, with at least 7 days, 20 hours and 10 kWh, else exactly
  1.0; a forecast hour from 0.1 kWh is measured (winter days are mostly weak hours). The same ratio of the last 4 days alone
  (`SOLAR_RECENT_DAYS`, at least 3 days, 8 hours and 3 kWh; published as `recent`) can only lower it: the plan counts on it only when
  it is below `SOLAR_RECENT_MARGIN` (0.9) of the 14 day factor, so the swings of a forecast that is right on average do not move the
  plan (`basis` says which one is used). A sunny spell never raises the factor above the 14 day one, and without a 14 day factor
  (under 7 days) the recent one is shown, never counted on (user decisions). Known limits: curtailment that is not caught
  (option `solar_export_limited` off; hours of BattMind's export stop are always left out, skip reason `export_stop`)
  counts as low sun and can hold the factor down, and a few dark days with a small forecast
  can lower the next clear day until its own hours are measured. It multiplies `pv_estimate` before the house consumption is taken off. A new forecast source starts the data again.
  Data of Forecast.Solar stored without `reading` (`SOLAR_CORRECTION_READING`) is dropped once on Home Assistant 2026.11
  or later (user decision: it may have been measured against hours read one early). The
  what-if replay and the score keep the forecast as it is; with the switch off the plan, the hash and the attributes are as before,
  and the attribute `solar_correction` is emptied once when it is turned off.
- The plan can be cautious with the solar forecast (switch `solar_forecast_caution`, off by default, **user decision**; `engine/solar_caution.py`, `utils/solar_caution.py`). Off, the plan is exactly as without it. On, the deduction grows evenly to its full size 48 real hours ahead: Solcast's `pv_estimate10` per hour, else 40 % of the production. An unusable low estimate is never "no deduction", and the same thing is never deducted twice together with the solar correction.
  - In `solar_prediction_db[day]`, `total` is what the plan counts on; whatever measures or judges the forecast reads `total_normal` when it is there, so the switch never feeds back into the learned factor.
  - In an hour whose whole surplus the caution takes, `house_left` is the part of the house's use the sun does not cover, and `gross_kwh` the whole use. Never count the whole use there: it would make the deduction 100 %.

- The charging power taper (`utils/taper.py`) is learned from the battery's own power and level (the same measurements as
  the efficiency, `measure_efficiency(details=)`) and only from hours that proved a grid charge (plan check `ok`, grid
  charging held 3/4 of the hour, the whole measurement inside such hours): a charge limited by the sun must never teach a
  cap. The recorder history is deliberately not read for it (it has no plan). A cap is the 90th percentile of a band, only
  relative to the best judged band, never above the configured rate; with `learn_charge_taper` off or too few measurements
  the plan is exactly as before (every new path returns the old value without caps). Every optimiser charge goes through
  `step_hour()`, which walks the hour through the bands (`charge_energy_kwh()`); the rules use the same figure
  (`taper_rate_at()`, the level forecast, `kwh_available_in_hour()`), and `taper_cuts()` + `apply_taper_to_rules()` cut the
  rules' charge hours that the taper (not the room) limits. The invariant "planned grid charging never exceeds the charge
  power" therefore means the tapered energy of the hour. The what-if replay has no taper.

- Discharge taper (`utils/discharge_taper.py`, switch `learn_discharge_taper`): the plan counts on the learned discharging
  power per 10 % band, learned only from hours that proved a forced discharge (one value per day per band, a day with fewer
  than 2 measurements in a band does not count; an EMA of the days; bands below the lowest measured one only from the trend).
  When the rules control, `discharge_taper_cuts()` + `apply_discharge_taper_to_rules()` cut sale hours to what the battery
  gives (later hours: to the tapered kWh, and each sell period to its share of the hour's rate; the current hour: by the
  tapered share, so the elapsed part of the hour is no cut). After a cut the other rules' sales are checked against min.
  kWh per sale only, not min. total profit (user decision: the profit per kWh is unchanged and what the sale was paired with stays planned). Missing
  measurements, or the switch off, give exactly the old plan.
  *Buy to sell* sizes each sell period with `discharge_rate_at(..., hours=1/periods)` from the level its own charge gives;
  the cut pass holds the hour to what the battery gives (the other selling rules divide the hour's rate by the periods).
  Its sales are therefore cut as a rule in a taper band, so they are checked against min. total profit again after the
  cut and dropped with their charge when under it (user decision).

- *Standby use in the plan* (switch `standby_drain_in_plan`) is opt-in and off by default. It is counted only when the switch
  is on, the measurement is judged, it flows into the battery system, and the measured round-trip loss is not in use. It is
  never counted in the what-if replay. The order is: spare sun, then bought with a grid charge, then from the battery above
  the minimum, then bought at the minimum. The value table is interpolated only with a drain, and drain 0 must give exactly
  the plan without it. With a drain there is no grid charge into less than `MIN_GRID_CHARGE_KWH` of room, except for the
  full charge.
  A measured (learned) efficiency curve in use holds the standby use of the part of an hour that charges or discharges with
  it at a power from its lowest step up (user decision, `standby_curve_share()`); a sale keeps room for all of it and the
  storm need keeps it. The rules' own profit checks do not count the drain (user decision: documented), and standby taken
  from the battery carries no wear.

- A charge session runs in its own price period (`current_hour_in_charge_hours()`); the rest of its hour holds: a charge
  hour has no discharging, no old-energy sale and no solar block (`add_charging_session_to_day()`). The plan is made again
  when a price period starts (`plan_inputs_hash()`), and a period start the planning interval misses gets an extra run.

- Solar forecast sources: `forecast_entity_id` accepts Solcast (read from `detailedHourly`) or a sensor of Forecast.Solar
  or Helios Forecast, read through the HA energy platform (`async_get_solar_forecast`) and normalised by
  `utils/solar_forecast.py` into Solcast-shaped hourly rows in `snapshot.solcast`.
  - `KEY_SEMANTICS` lists the supported integrations: Helios keys are hour starts. Forecast.Solar keys are period ends
    before Home Assistant 2026.11 and period starts from 2026.11 (`next`); `key_semantics()` picks by the version and the
    platform's `energy_by_period_start`, and gives no rows when the two disagree.
    Missing, invalid, partial or out-of-window hours are left out, never 0. Forecast.Solar planes are summed via the
    Energy dashboard prefs only for hours all planes cover.
  - `utils/solar_forecast.py` and `tests/test_solar_forecast.py` are byte-identical with Cable Juice Planner; change
    both together. The Solcast repair and the dashboard's Solcast entities apply only to Solcast.
  - The solar prediction lists (`solar_prediction_db[day]['total'/'total_sell']`, `solar_kwh_prediction`) are indexed by
    hour of the day: hours without any value are 0.0 up to the last known hour, and `known_hours` /
    `solar_known_hours` counts the real ones. A complete day means `known_hours == 24`, never `len == 24` alone.
- **Explaining the plan (`engine/plan_value.py`):** why a day has no grid charging (`charging_plan[day]["charging_sessions_empty"]`) and what a kWh in the battery is worth now (`stored_kwh_value` on `powerwall_action`) are read off the finished plan through the optimiser's own tables (`Rerun`, `Solved`). They never change the plan, and a failure gives no reason and an unknown value. A wrong reason is worse than none: what is not certain is the code `unknown`, never a separate estimate.
- A limit on sales (`sale_off`, `sale_profit`) is only named when the plan made without that one limit charges that day to sell. `later` must be a charge the plan makes, `covered` needs a plan without any later grid charge, and with the rules in control `closed` needs a purchase the charge would certainly have spared, in an hour the rules may charge in for that day (`charging_window`). The main fuse is never a reason, because the plan does not count on it.
- The value is the real-money difference to the plan the optimiser would make with 1 kWh less (2 % of a battery over 50 kWh), after discharging loss and wear; min. profits only steer. It must equal a fresh optimisation from that level, or be unknown (`MAX_NEW_TABLES` caps the work). It may be negative. A failed calculation or missing prices clear it on the sensor and in the overview.
- The tables of every round are kept until the plan is explained: store the shared option objects in them, never a new tuple per level. The what-if replay skips all of it (`ReplayInputs.explain_plan`). A new field of `OptimizerHour` or `OptimizerConfig` is part of the key in `Solved.get()` by itself; add it to the random scenarios in `tests/test_plan_value.py`.
- `appliance_advice` (`engine/appliance_advice.py`) only advises: it follows the finished plan with and without the run and never changes the plan or the control. Energy 0 (the default) is off (`not_set`): never guess an appliance's use. Battery energy is never free. Missing or stale data, a battery that does something else than the plan, learning, and energy the battery is kept for give `no_advice` with a reason or leave the start out, never a favourable default. `AppliancePlan` is a read-only snapshot also read from an executor thread: build it whole, assign it last, read it once. `cheapest_start` without `energy_kwh` must answer exactly as before.

### Refund (buy price)

Refund (user decision): every bought kWh gets it, a sold kWh never does; buying to sell only when the sale pays after
loss, wear and the wanted profit. `Pricing.buy_value()` takes it off (4 decimals, may be negative) once, where a buy
price becomes money or is shown: the planner's price copy, the booking's live price (`recorded_prices` are already
valued), the battery price, the price chart, the offline-hours table, the score, the day summaries and the what-if
hours; the replay engine's `buy_value()` returns the price unchanged. Providers, `get_grid_prices()`, the cache and the
recorded analysis hours stay as published; the buy lists of `kwh_avg_prices_db` are stored without the refund and every
reader adds it back (`buy_refund()`). Without a price provider the refund is 0. `SCORE_VERSION` was deliberately not
raised for it.

### Battery price and hours without a price

`battery_unit_price()` is the raw price of the energy in the battery; `get_powerwall_kwh_price()` adds loss and wear
once, and the rules and the optimiser start from the raw one. It walks the measured hours newest first, as far back as
the buffers go (`HISTORY_BUFFER_HOURS - 2`, about two days), until the charges hold more than the energy above the
minimum level (at least the energy of that level). Only without a priced charge there is it the average of the cheapest
buy prices of the last 24 hours, as many as a full charge takes (user decision). The charging history is used the same
way: newest first until it holds the battery level (user decision). Wear is per kWh, never per history row. A plan hour
without any price has price and cost `None` in `hour_cost_prediction`, is ranked last and is never a reason to charge.
Never read a price with `.get(…, 0.0)`.

When the charging history only covers a part of what the battery holds, the rest gets its own price (user decision,
`uncovered_energy_price()`): the charges measured in the hours the history has no row of, newest first, the running hour
only up to now, an hour under `UNCOVERED_MIN_CHARGE_KWH` not counted; without a priced one the cheapest hours of the
last 24. Without any price for the rest, or without a measured battery level (never the 100 % fail-safe), the price of
the history holds for all of it: the rest is never free for lack of data. The what-if replay has no measurements and
only uses its history. The rest has no age (it is in the sums of `battery_expenses`, without a time). Accepted (user
decision): once the measured hours are older than the buffers, the rest goes over to the cheapest hours, also when that
lowers the price; don't report it as a bug.

The energy in the battery is never free for lack of data (user decision): without a priced charge and without any price
in the last 24 hours it costs the highest known buy price, also of coming hours (`_highest_known_price()`); 0.0 only
when there is no price at all. When the estimate itself fails, a sell price of 0 or below is replaced the same way.

Money of the battery (user decisions): the house takes the sun first, the whole house, also a car and other consumers
the forecast ignores. Only what is left goes into the battery; the rest of a charge is bought. The booking, the battery
price and the solar kWh sensor split a charge with `charge_shares()` (`utils/power.py`); `split_flows()` of the analysis
and the what-if surplus follow the same order. Charged grid energy costs the buy price, sun what it could have been sold
for. Every kWh out of the battery costs what the energy in it cost; what covers the house saves the buy price, what goes
beyond the house earns the sell price (`hour_flows()` in `engine/history/queries.py`). The sun the house itself uses
saves the buy price too, but it is not the battery's money: the charging history does not book it (the score has it in
its grid cost).

### Sell price (`calculate_sell_price()` in `prices/base.py`)

Decided with the user: selling a kWh costs the **sell fee + Energinet's net
tariff (`transmissions_nettarif`) + system tariff (`systemtarif`)**, which the
electricity supplier charges for selling. Formula:

`sell price = price − every tariff/tax/surcharge in the price − (sell_fee + transmissions_nettarif + systemtarif)`

- Strømligning's sell sensor is a consumer price: it includes the
  distribution tariff (`tariffs`, per period), net tariff, system tariff,
  electricity tax and surcharge, so all are subtracted, and the net and
  system tariff once more as selling costs. Key mapping as Energi Data
  Service: distribution -> `tariffs`, nettariff -> `transmissions_nettarif`.
  The distribution sensor only has today's periods; other days use the same
  time of day from the latest known day (0 would give too high a sell price).
  A tariff sensor that is not selected is 0, so the sell price is too high by that
  tariff (select all five). A selected one that gives no number (gone, unavailable,
  unknown, text), a distribution sensor whose `prices` attribute has no valid rows,
  or a time before its first row on the latest known day is an unknown tariff: NaN
  (`_state()` and `_distribution()` in `prices/stromligning.py`, `snapshot()` in
  `prices/combined.py`), which drops the sell price instead of making it too high
  (user decision). Cable Juice Planner does the same. While a selected tariff is
  unknown at a read, the prices are read again at the next cron runs, at most 3
  times an hour (`_read_prices_again_when_a_tariff_is_unknown()` in
  `coordinator/events.py`), before the full read at minute 2.
  The repair in `docs/getting-started.md` only covers a configured sensor that
  later goes missing.
- Energi Data Service: a sell sensor with a `tariffs` attribute includes
  them. A sell sensor without it is a raw price (tariffs in the price = 0); the
  selling costs (net and system tariff) then come from the buy sensor's
  `tariffs` attribute (`get_sell_costs()` / `eds_sell_costs()`, what-if:
  provider `sell_costs`).
- `sell_fee` is what the buyer of your electricity charges for buying it (user's definition).
- Energy Price Forecast has no tariffs in its prices: sell price = the price of its sell sensor − `sell_fee`. The page
  requires the sell sensor and refuses a retail sensor or the buy sensor as the sell sensor (the retail price is higher than
  what a sale pays). An entry without one (a backup restored in the options menu) sells at its buy sensor's price less the fee (decided with the user): higher than a sale pays.
- Energy Price Forecast in a market without published prices (empty `raw_today`/`raw_tomorrow`, today only in
  `raw_forecast`) is refused on the price page (`price_sensor_forecast_only`), for both the buy and the sell sensor: past
  hours of today would have no price. Its own price source (Nord Pool/ENTSO-e) gives such a market published prices. A
  forecast never fills a slot that has a real price (`_combine`, per slot of the common interval, also across providers), and the
  price history stores only real prices.
- An entry that already has such a sensor (set up before, restored from a backup, or whose own price source was removed
  later) gets the repair `energypriceforecast_forecast_only` (`DependencyWatcher._check_forecast_only()`), only once the
  sensor has had only a forecast for about an hour (late prices make none). A sensor that can't be judged (unavailable,
  unknown, no price rows yet) is never judged: it neither creates nor removes the repair. A repair the user ignored stays
  ignored (do not delete and recreate it). A restored state of a sensor that Energy Price Forecast no longer provides
  does not count while its entry runs. Do not use the `freezer` fixture to test it: the clock is `_utcnow()`.
- A price sensor whose unit makes its prices 100 or 1000 times off (`price_unit_error()`: a subunit such as ct/kWh on any price
  key except Wattcast's own price key, which accepts exactly ct/kWh, read as euro; per MWh or per Wh on an Energi Data Service,
  Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot, Octopus Energy or Nord Pool key, per Wh on an Energy Price Forecast key, in the history too
  (`price_unit_divisors()`); Energy Price Forecast converts its own per MWh) is refused on the price
  page and, while running, gives no prices (`_wrong_unit()` in the providers: the next provider or the stored prices fill in,
  never a price that is too high). Its recorded history is left out of the what-if (`price_unit_divisors()` returns None), and the
  health check repair `price_unit_scale` names it (`CombinedPriceProvider.price_unit_problems()` judges a sensor of `PRICE_SENSOR_KEYS` by `price_unit_error()`
  of its key, so Wattcast's ct/kWh and Energy Price Forecast's own per MWh are not flagged, any other entity of a price integration
  (Strømligning, Octopus Energy, the tariffs) by its unit alone with `price_unit_wrong()`, and Wattcast's forecast sensor not at all (its provider
  checks its unit). Only the first group is refused by the providers; a Strømligning sensor in the wrong unit is flagged but still used; no grace time).
- Spot forecast providers (`prices/spotprices.py`: Spot Forecast, Elprisprognos, Wattcast; pure row parsers in
  `prices/spot_rows.py`, the same file in both repositories) give wholesale prices, not retail prices. Buy price = spot ×
  (1 + `spot_vat`/100) + `spot_surcharge`; sell price = spot − `sell_fee`, with no VAT or surcharge. `spot_vat` and
  `spot_surcharge` have no default (None), are asked on the fee page only when such a provider is chosen, and a provider
  without them raises instead of giving prices, never a default of 0 (a 0 entered by the user is valid). Published rows are
  real; a forecast row never fills a slot that has a published price, and today's hours without a published price are not
  planned. Their recorded state is a wholesale price, so `records_history = False` keeps the recorded state of the sensors out of the
  price history, the analysis and the what-if (the combined provider still names the sensor in messages); their published
  prices are still stored in the integration's own price database. Wattcast needs its forecast sensor too and gives
  ct/kWh; its unit rule is the only subunit exception, and its forecast sensor's `forecast_unit` must be ct/kWh too (else
  no prices, one log warning, no repair). A spot sensor with price rows but none published is
  refused on the price page (`price_sensor_no_published`), and while running it logs a warning once; there is no repair
  for it. Spot Forecast is not offered in Denmark. Fixtures are synthetic, built from the documented row shapes: no running
  installation of the three integrations was checked.
- Providers of published prices (`prices/publishedprices.py`: EPEX Spot, GE-Spot, Octopus Energy, Nord Pool; pure row parsers of
  the first three in `prices/published_rows.py`, the same file in both repositories) read the prices the user's own integration
  publishes. They have no forecast (`has_forecast = False`: alone they are refused by `provider_errors()`), so a provider with a
  forecast fills the days after tomorrow; they stand before the estimating providers in `PRICE_PROVIDER_PRIORITY`. The buy price is
  the price of the sensor as it is (no VAT or surcharge of ours). The sell price is the wholesale price less `sell_fee`, never the
  buy price, and it exists only where the user's integration has a source for it: EPEX Spot's Market Price sensor, the required
  second Nord Pool sensor, GE-Spot's `raw_value` only from a `data_source` that is known and has a market price (not Strømligning
  or Amber), Octopus Energy's export rates. A missing sell sensor means no sell prices (never the buy price). Octopus Energy
  without an export tariff sells at 0 less the fee (`sells_nothing`) in every hour of the buy prices, also on the days a
  provider with a forecast fills (`_apply_sells_nothing()` in `CombinedPriceProvider`). Only today's and tomorrow's rows are
  prices (GE-Spot's tomorrow only while `tomorrow_valid is True`). The real prices of a provider are the price of the whole
  hour: `_combine()` repeats an hourly price over every slot of the common interval, so the quarters of a later provider never fill a
  slot of it. Octopus rates
  are pounds (an event entity has no unit; a rate above `OCTOPUS_MAX_PLAUSIBLE` is pence, so no prices), `records_history` is
  False for Octopus Energy (the state of its entity is a time), and GE-Spot has no recorded sell sensor. The price pages refuse
  a sensor without price rows (`price_sensor_no_rows`), the same sensor as buy and sell price (`price_sensor_same_sensor`), a
  sensor in the wrong role (`price_sensor_wrong_role`: EPEX Spot's Market Price and Total Price swapped, an Octopus Energy
  import event as export or the other way, found from the entity registry's unique id) and EPEX Spot's non-exchange sources
  (`price_sensor_not_exchange`). The Nord Pool provider is a subclass of the Energy Price Forecast provider and must not inherit
  its sell fallback, its MWh conversion or its checks. Fixtures are synthetic, built from the upstream integrations' code: the
  unit of GE-Spot's `raw_value` and Octopus Energy's entity ids and date formats were not checked against a running installation.
  A key twice in a json translation file is read without a word (the last one wins); `tests/test_published_providers.py`
  checks that no file has one.
- What-if without a sell sensor (a restored backup may lack it): Energy Price Forecast follows the live prices (the history of
  the buy sensor less the sell fee), but is not given a module payback or year estimate (`sell_price_from_buy_sensor`, the retail
  price is higher than what a sale pays). Energi Data Service does not: its tariffs attribute is not recorded (its
  `_unrecorded_attributes`), so the buy history cannot be turned into a sell price and the what-if keeps reporting that the sell
  price history is not available.
- A fixed solar sell price with no sell price history for an hour's price source values that hour's sales at the fixed
  price (user decision: keep the figures and warn), too high while the spot price is above 0. The what-if counts those
  hours (`sell_history_missing_hours` and `fixed_sell_price` in the result's assumptions) and warns with the main
  result. Results saved before the count get a neutral warning.
- The country of the prices (`price_country`, stored as `prices.country`, default `"DK"`: an entry, backup or import from before it
  is Danish, no migration) is chosen next to the language on the General page of the options and, in the config flow, on its
  own `country` page right before the price provider page (the country first, then the providers), not on the price provider
  page. Home Assistant's country is only a suggestion there for a new entry (a restored backup or an import shows its own as the
  default), and a new entry outside DK starts with Energy Price Forecast. The price provider page lists only the providers that have prices in the country (`providers_for_country()`) and
  names the others in its description (`unavailable`). Changing the country on the General page leads on to the price pages when a
  chosen provider has no prices in the new country. `provider_errors()` (`prices/availability.py`) refuses a choice with no forecast, and a
  provider with no prices in the country as a second guard (the selector rejects it first); it runs only on the price provider
  page, never on an unrelated page of a running setup. Every provider class has `countries` (None = any; Energi Data Service: the regions of its own integration; Strømligning: DK) and `has_forecast` (a
  property of the provider, not of what its sensor shows now).
- A price provider is confirmed per country only by hand: `confirmed_countries` on its class (a subset of `countries`),
  added when the user has seen it work with real data. Passing the self test or the automated tests (synthetic fixtures)
  never confirms one; so far Energi Data Service and Strømligning in DK are confirmed (user decision). The price provider
  page marks the offered providers not confirmed in the country with 🧪 before the name; they stay selectable. It lists the
  providers in two open sections by `has_forecast` (`provider_sections()` in `prices/availability.py`): with a forecast, and published prices only, each in the order of
  `PRICE_PROVIDER_PRIORITY`. Its description and the section texts stay short, and the section texts name no providers (a country
  may not have them). The description shows the offered providers in
  the order of `PRICE_PROVIDER_PRIORITY` (`priority`). The mark comes from the option value `<provider>_unconfirmed`
  (`ProviderSelector` in `flow/schema.py`), translated in `selector.price_providers` as 🧪 followed by the provider's name, so the
  list stays in the user's own language: keep `translation_key`, accept the plain name too, and store only the plain name.
  `prices/verification.py` (the same file in both repositories) is the self test: each provider is judged on its own prices,
  never the combined ones; the results are True, False or None, and None (tomorrow's prices before 20:00, a buy or sell sensor
  without a state, no sell prices unless the provider sells nothing) never counts as passed. Today only the slots from the
  current hour count; a False becomes None while another sensor of the provider has no state; a failed update fails even with
  old prices left. The prices are judged at the moment they were read (Cable Juice Planner: `last_update`, its price snapshot
  can be older than the job). A missing last hour of the day is tolerated (a market day can end before the local day): today
  until 20:00, in tomorrow's prices also after it. It only reports, in the
  attribute `price_check` of `sensor.battmind_powerwall_action`, keyed by provider name with no entity ids; no price, plan,
  repair or store depends on it. The price check
  on the Settings view links to the issue form `.github/ISSUE_TEMPLATE/price_provider_verification.yml` (*Price Provider
  Verification Report (Confirmed)*), pre-filled with only the provider names, the country, the versions and the `price_check`
  results (no entity ids, prices or other user data); the integration sends nothing itself, and the form's field ids must
  match the link's query parameters. A report never confirms a provider by itself: the maintainer adds the country to
  `confirmed_countries`. `docs/tested-integrations.md` lists by country what is confirmed and what is not; its tables come
  from the code (`tests/test_tested_integrations.py` fails when they differ), so update the page with every confirmation.
- Solar forecast sources (`utils/solar_sources.py`, the same file in both repositories): a source is confirmed only by hand
  via `CONFIRMED_SOLAR_SOURCES` (so far only Solcast PV Forecast, user decision). The flow asks for the source on its own page
  before the solar page (marked values as for the price providers, `ProviderSelector`); no source is stored, it is read from
  the platform of the forecast sensor, and a sensor whose platform is unknown is never cleared. A stored
  sensor that is not from a source's integration preselects nothing (step `solar_forecast_source_unknown` names it): a guess
  would relabel it. `solar_source` names where the rows were read from. Each
  choice has its own solar page (step ids `solar`, `solar_solcast`, `solar_solcast_ready`, `solar_forecast_solar`, `solar_helios`,
  `SOLAR_PAGES` in `flow/pages_solar.py`) that holds only its own texts. The Solcast page says that all needed sensors are ready only
  on `solar_solcast_ready`, when `solcast_flow_problems()` finds none; no Solcast sensor at all is a problem. A
  submitted sensor whose list of problems differs from the one shown brings the page back once (it informs, it never
  blocks). BattMind judges all seven days while the Advanced page is still to come. The two
  Strømligning pages do the same with the step ids `<page>_ready` and `<page>_missing` (each judges only the sensors it can
  take, `STROMLIGNING_PAGE_PREFIXES`): never show an empty list as the answer, and never "ready" when there is no sensor. No price
  page may trap the user: its required sensors are optional in the form. A page sent without one stays and marks the field
  (`price_sensor_required`); sent again with the same ones missing and no other error, it goes back to the price providers
  with the values kept (`_async_page`). A flow never gets past a price page without the sensors that page requires. An empty sensor field goes back to the choice: a flow has no back button, so
  no check may leave the user without a way out. Choosing a source clears a stored sensor whose known platform is another one. The attribute `solar_check`
  states only facts about what the forecast delivers (source, confirmed, and per day the
  hours with a value and their kWh), never passed or failed: a missing
  value for a dark or partly dark hour can't be told from a missing forecast. The Settings view shows it only with a forecast
  configured, with a link to `.github/ISSUE_TEMPLATE/solar_forecast_verification.yml`; the link carries no kWh, entity ids or
  other user data, and the form's field ids must match its query parameters.
- `sell_fee` is stored positive (`abs()`) and is always subtracted.
- The price chart (`dashboard/price_chart.yaml`) is the Energy Price Forecast chart with its data source replaced by
  one inline `adapt()`: it reads the prices the plan is made on, whatever provider gave them, from attribute `price_chart` of
  `sensor.battmind_powerwall_action`. The attribute is set with every price update (`Pricing.update_grid_prices()`, `Pricing.price_chart_rows()`,
  `prices/chart_rows.py`, the same file in both repositories), not by the plan, which may not run: one row `{time, buy, sell, forecast}` per
  price period (15 minutes or an hour) for 7 days, real and forecast in one list. The sell price in it has `sell_fee` off already, so a
  chart never takes it off again (a test checks that the chart has no placeholder); it is `null` where the plan has none (a sell price from the
  price history is one), never the buy price or 0. The forecast zone starts at the first forecast period and is empty without one.
  It sits on its own hidden 0..1 axis with the value 1, so it fills the chart's full height whatever the prices. Prices may be
  0 or negative: the title shows the true lowest, mean and highest price; only the ends of the colour scale are 5 % in
  from them, never past the mean. A chart's
  card lists the plan entity in `entities` (an empty list never re-renders the card, so the chart would stay as it was at
  page load). The only external entities the chart may name are `sensor.price_chart_provider` and the Solcast sensors (a
  test checks it). Keep the attribute, the chart and its tests in step. `../ha-dev/tools/chart_check.py` runs the charts in headless Edge against the real combined provider
  (Strømligning and Energi Data Service have no stubs there, so they are not run).
- `plan_inputs_hash()` includes the sell prices, so new sell prices replan.

### Values for other consumers

- `battmind.hold_battery` (`engine/battery_hold.py`, `coordinator/battery_hold.py`) keeps the battery from discharging for
  another consumer. The name, the fields `config_entry_id`, `minutes` (0-60, 0 releases) and `source`, and `held` in the answer
  are a contract with Degree Dealer's extra heat sources: change both. A hold only changes the published action
  (`discharge_allowed` to `force_solar_only_charging`), never the plan, and never uses `battery_stopped`, which the blueprint's
  fail-safe does not lift. A planned sale and hours of max. age discharge go first. A hold ends by itself and is not kept over a
  restart.
- `engine/live_values.py` publishes `cheap_now`/`expensive_now`, `price_now` and `flexible_surplus` after every
  `charge_if_needed()`, also when the plan fails; each value has its own try and becomes unknown with `reason` on error.
  `_unknown()` clears every attribute (the coordinator merges attributes per key).
- Cheap/expensive hours use only real prices (`real_hour_price()`, with the refund); only a day's last hour may be
  missing (`MARKET_DAY_EDGE`: a market day that ends at 23:00 local time, like Octopus Energy, gives it with the next day's
  prices), then the hours are chosen among the known ones. A day that was complete is remembered in `live_day_prices` for
  the rest of the day (not over a restart). One order (price, hour) for both, the
  expensive one reversed, so an hour is never both. The binary sensors follow the clock themselves from `hours` and are
  off after `known_until`.
- `price_now` and `flexible_surplus` read the raw states of the last planning interval (`interval_power_values()`, never
  the hourly-statistics blend of `power_values()`). A lost house or battery reading gives unknown, never 0 W; a solar
  sensor without a number counts as 0 W (the safe side). Own-meter chargers count with what they show, also when stuck.
  The battery reserve follows the action sent (`_published_action`). Both expire at `valid_until`.
- `price_now` has no state class: its unit text follows the UI language, so long-term statistics would change unit.
- Settings in `LIVE_SETTINGS` are left out of `plan_inputs_hash()`: they do not change the plan.
- `export_stop` (`engine/export_stop.py`, `utils/export_stop.py`; user decisions: a binary sensor plus the blueprint
  `export_stop.yaml`, not a seventh action; threshold 0; no limit on the number of stops) is on only while all hold: the switch
  is on (on by default), the sell price is not fixed (`production_price` is -1.0), the action is not `force_discharge`,
  and the real (`:real` source) finite sell price of the price period going on is strictly below the threshold. A missing,
  forecast, stale or made-up price is off, and so is a provider that `sells_nothing` (Octopus without an export tariff:
  its synthetic 0 less the fee is no price). The threshold is never price-scaled. BattMind only publishes the sensor and
  never commands the inverter; the blueprint runs the user's own stop and restore actions. Its three entities have their own
  dashboard section "Export stop" after "Selling" (user decision), not under "Power for other consumers".
- There is no daily cap on stops (user decision: every period below the threshold is stopped). Stop hours live in
  `analysis_db["export_stop"]` (kept 15 days, part of backups); the stop count of an older backup is dropped on load. Stop
  hours are left out of `solar_available_db` and of the solar correction (skip reason `export_stop`).
- The entity is off at `period_end` and unavailable after `valid_until` (and until the first calculation after a
  restart): never a stale "on". The plan does not count on the stop (a curtailed period is still costed as sold;
  planner treating it as cost 0 is a later phase, only with the user's agreement).
- The blueprint restores only after the sensor has been off for `restore_delay` (default 120 s), because the sensor can
  go off for a moment at a period change; unavailable/unknown restore at once, as does a reload while the sensor is off.
  Stop actions repeat every `repeat_minutes` only while a given export-power sensor still shows export above the limit
  (or is unknown, or not given). It must never switch the solar inverter off (documented in its description).

### Bundled blueprints

- Every `blueprints/*.yaml` is installed and exported; `automation_inputs`, `blueprint_automation_lost` and the
  automation test only look at `battery_control.yaml`. No input of another blueprint may be named `battmind_action`.
- The "anything to do?" check lives in `conditions:`, so `last_triggered` is the last switch (minimum times hold over a
  restart, since it is restored) and a check without a change never moves it.
- Jinja branches render `{{ true }}`/`{{ false }}`: plain `true`/`false` text is a truthy string. A `condition` in a
  nested `if/then` only stops that sequence; a `wait_template` timeout with `continue_on_timeout: false` aborts the run.
- `relay_by_price.yaml`: opening a relay never waits on the rest or the other relay; closing needs both relays known and
  (SG Ready) the other reading off, re-checking Allowed and the hours after the wait. Relay 1's closed time counts from
  `min(last_triggered, last_changed)`, its rest from `last_changed`. `solar_surplus_switch.yaml`: without a surplus
  number the consumer is never turned on (except in cheap hours) and is turned off after its minimum time on.
- Blueprint tests set up the `homeassistant` integration, avoid `async_block_till_done` around delays and waits, and turn
  the automations off at teardown (the 5-minute check is a timer).

### AI tools (Home Assistant LLM API)

`llm_tools/` (read-only), `llm_control/` (changes) and `coordinator/control_state.py`; what the user is told is in `docs/ai-tools.md`.

- Two APIs: `battmind` is read-only and must never get a write path; `battmind_control` may make a few listed changes.
- Register both first in entry setup and keep them over unload, reload and failed setup. Remove them only with the last
  entry: an agent with an unregistered API fails completely.
- Every change needs a preview and a single-use code bound to action, values, target, user and agent. If the state
  changed, give a new preview.
- Write in the entry's own task, shielded from cancellation, and read back before saying it changed. Undo only our own
  values.
- Check control permission on the matching dashboard entities. Codes and the change log stay in memory.
- Missing or stale data is reported as such, never as a current value. Keep the AI docs page in step with the tools.

### Backups

- Backups (`management/backup.py`): `BACKUP_FORMAT` is the format this version writes and reads. Raise it whenever an
  older BattMind could misread a newer backup. `load_backup()` refuses a format that is not an int from 1 to
  `BACKUP_FORMAT` (a file without the field is format 1), before anything is exported, unloaded or replaced;
  `list_backups()` leaves such a file out with a warning.

### Debug export

- The export is offered in the dashboard's Settings view, not as a badge on
  the overview. Where it is written and how to replay a file handed in by the
  user: `docs/development/debug-export.md`.
- The `Redactor` anonymises entity ids, names, locations, and secrets. Keep
  `management/debug_export/` in sync with the CJP copy. Zone names and the places trackers and people show become
  `zone_N`; `home` and `not_home` stay. The values of `time_zone` and `tz` are never replaced, because the replay reads
  the time zone. BattMind differs on purpose in one place: `_places()` reads current states only (BattMind reads no
  location, so no snapshot holds one).
- The `Redactor` patterns are strict on purpose: they also run over the times, prices and ids the replay needs. Order
  matters: URL before e-mail, IPv4 before IPv6. Not covered: phone numbers and coordinates in free text, `device_id`
  values, lowercase VINs, MACs without separators, `token=...` in free text, a shortened IPv6 address of only two
  groups of digits.
- Any logged-in user may download a debug file, also through the signed link of the notification; only creating it
  needs an admin (user decision). The gaps in free text are accepted (user decision).
- Besides the coordinator data the export holds `blueprints` (the bundled
  blueprint's automations from `automations.yaml`, read only, with inputs and
  automation state; the installed blueprint files with their content only
  when they differ from the bundled one), `devices` and `integrations`
  (platform, manufacturer/model/firmware, integration version and config
  entry states). Device and config entry names, serial numbers and
  identifiers are never exported. The `Redactor` names blueprint input
  entities after their input and keeps registered service names
  (`number.set_value`), except `notify`/`script` services. Since 2026.10 a
  device has `config_entry_id`; `config_entries` is deprecated, so support
  both (minimum is 2026.11; the `config_entries` fallback can be removed).

### Health checks (repairs)

- `management/health_checks/` (`HealthWatcher` in `watcher.py`) raises the repairs `entities_missing`,
  `entity_units`, `blueprint_automation_lost`, `plan_not_followed` and the
  value scale repairs below (`power_without_unit`, `battery_level_fraction`,
  `price_unit_scale`). They
  only inform; none of them controls anything (the findings of `battery_sign_wrong` and `battery_power_unsigned` also reach the main fuse limit, see below). `plan_not_followed` reads the
  published `plan_check` attribute and needs `PLAN_MIN_CHECKED_HOURS`,
  `PLAN_MIN_MISMATCHES` and a match below `PLAN_MAX_MATCH_PERCENT`; its lines
  show charged/discharged kWh, so an opposite action is visible there. Being
  unavailable is not a repair. `engine/engine.py` `is_entity_available()` is
  called only for the house consumption sensor: from `inverter_available()`
  (solar configured) in the planning run (`local_energy_prediction()`) and at
  minute 59 of every hour, and from `power_values_to_db()` at minute 59 of every
  hour. Each call that finds the sensor unavailable logs a warning. Once more
  than 30 minutes have passed since the first such call (counted per
  integration, reset by any call that finds the sensor available), it posts a
  persistent notification. The sensor needs an entity registry entry, which
  gives its integration; a YAML sensor without a unique ID gets no notification.
- Delete an issue only on a positive answer (the problem is gone), never on an
  unclear one (unavailable/unknown state, unreadable `automations.yaml`).
  Delete + create resets the user's "Ignore", while `async_create_issue` on an
  existing issue keeps it. Stop, unload and reload never delete the issues;
  only removing the entry does, and it also deletes the `.health` store. An
  unreadable store starts with the safe defaults.
- The store `battmind.<entry_id>.health` is deliberately not in `DB_NAMES`, so
  it is not in BattMind's own backup (`management/backup.py`) nor in the debug
  export. A full Home Assistant backup still contains it.
- Units follow `power_unit_known()` in `utils/power.py` (the unit without an
  `h` is mW, W, kW, MW or GW, or no unit); the battery level only in %. CJP
  has the same rule. BattMind reads every power value, statistics included
  (`units=None`), through `unit_factor_to_w` in `utils/power.py` (the config
  flow's own copy in `flow/detection.py` doesn't strip the `h`, so a kWh
  sensor just isn't suggested). Keep the rule in line with the code that
  reads each sensor.
- `blueprint_automation_lost` needs the automation to have been seen on first,
  so users with their own automation never get it. Automations without an
  `id` or outside `automations.yaml` (packages, YAML mode) are not found. A
  registry-disabled automation counts as off.
- Value scale repairs (decided with the user: inform only, no fix flow and no
  conversion, because a blueprint can read the same sensor itself):
  `power_without_unit` (a power sensor without a unit whose values over
  `POWER_SCALE_DAYS` stay at most `KW_LOOKING_MAX` with fractions, so kW read
  as W), `battery_level_fraction` (every value 0..1 with fractions) and
  `price_unit_scale` (a price entity in a subunit, per MWh or per Wh, judged by
  its unit, and for the price sensors also the key it is configured under (`price_unit_error()`), through `CombinedPriceProvider.price_unit_problems`). The
  verdicts are in `management/value_checks.py`, the same file as in CJP
  (change both together, with `tests/test_value_checks.py`): True, False or
  None, and None never clears a repair. History is read in the recorder's
  executor, at most once per `VALUE_RECHECK` per sensor, and only for a
  sensor whose current state could be in the wrong scale. The flagged sensors
  are kept in the `.health` store (`values_flagged`, and `values_known` for
  the repairs whose list is known); with a known list for that repair the
  repair goes when no sensor is flagged any more. A repair's list is known
  only when it was read intact from the store or one check judged every
  sensor of that repair (True or False), or when the repair is not in the
  issue registry (nothing to forget: a fresh start knows its empty list). A
  lost store, a store without `values_known` or a malformed entry while the
  repair is open leaves it unknown, and then every sensor must be judged fine
  before the repair goes.
  `price_unit_scale` keeps no list: it goes only when every price entity was
  judged.
- `consumption_frozen`: only the house consumption sensor (`home.entity_ids.power_consumption_entity_id`). Raised when its
  value has not changed for 6 h (`FROZEN_AFTER`, by `last_changed`); the hourly check makes it visible 6 to 7 h after the
  last change. Other sensors are not checked this way, because a steady reading can be real for them. The frozen value,
  its entity and its time are kept in the `.health` store (`consumption_frozen`: entity, value, since), so a restart keeps
  the repair and its earlier time. Startup grace (`CONSUMPTION_GRACE`: from a start or reload of the entry until the first check that is at least
  30 min later and reads a number, so in practice up to about an hour): nothing
  is deleted, the stored value and time are not replaced, and a lost store gets no baseline. An existing repair is raised
  again from the stored values (its Ignore is kept); a new one may be raised by the 6 h rule only when no repair for this
  sensor is open. After the grace the repair is deleted only on a positive answer: a finite number different from the
  stored one (at a check, or at once when the listener sees it while Home Assistant runs), the sensor no longer configured,
  or a repair that names another sensor while the stored value is lost (the two configuration answers at the first check
  after the grace). Unavailable, unknown and text keep it. Without a stored value (lost or malformed store), an open repair
  that names this sensor takes the value seen at the first check after the grace as its baseline; a repair whose
  placeholders are unknown (the issue registry restores them as None after a restart) is baselined and raised only by the
  6 h rule.
- The hours of a house consumption that stood still for 6 h (`engine/frozen_consumption.py`, the same time as the repair, but found
  by the engine in the history buffer at the hour end) are marked in `analysis_db["frozen_consumption"]`, the first ones too. The rows are
  never deleted: `learned_rows()` leaves them out where the consumption history is read for a forecast, and only while at least
  `LEARNING_MIN_DAYS` other rows of that hour are left and they are the majority, so a coarse sensor that is steady most nights keeps its
  nights and never puts BattMind back to learning. A sensor at 0 W while the battery discharges is not marked where the discharging is added
  to it. A restore merges the marks of the current database (the backfill writes the days since the backup). A new reader of the consumption history goes through `learned_rows()` (it also leaves out the holiday hours).
- `battery_sign_wrong` (`management/sign_check.py`, with the rule of `flow/detection.py`): raised when the newest 3 clear hours of the
  history buffers all contradict the sign setting, a rise and a fall of the level among them (a sensor without a sign must never raise
  it); cleared by the newest 2 that fit, or by another sensor or setting. Never turn the sign round automatically.
  `battery_power_unsigned` (the same module) is a sensor that shows one sign, or 0 W, in at least 2 clear hours of each direction: the
  fuse doubts it from then on, the repair waits until the direction changed twice (one change can be a sign that was turned round).
  Cleared only by a switch-over that fits the setting, never by old hours (or by another sensor,
  or when `battery_sign_wrong` takes over). While one of the two holds, also
  when the repair is ignored, the main fuse limit and the main fuse's own sensors count the battery power as unknown, never as a number.
- `export_stop_not_working` is cleared only when the sun could have exported more than the limit: a configured solar sensor without a
  number counts as 0 W there, so a night never clears it
  (the sun is compared with the limit, not with what the house uses).
- `battery_not_following` is the fast alarm for the action going on
  (`management/follow_watch.py`, pure timing; `coordinator/following.py`, what
  may be judged, read every minute from states only). Only `grid_charging` and
  `force_discharge` are judged: the other actions follow the house and the sun.
  It is raised after 5 minutes to settle and 15 minutes in which every sample
  is under 100 W in the direction of the action; less power than asked for is
  never an alarm (it may be a limit of the inverter or the battery), so a sale
  command that is lost while the battery covers the house is not found.
  Anything that can keep the battery from it, or a number that is missing,
  stale or has a doubted sign, is "not judged" and begins the time again. The
  blueprint's automation must be on; without one the plan check must have seen
  the battery follow.
- The finding is kept per action in the `.health` store (`since` for the text,
  `last` for the age), in one repair with a line per action. Only the action
  that is proven ends its finding: 3 minutes beyond what the sun or the house
  alone explains. A sale is proven by a consumption sensor that includes the
  battery's discharging, by an export above the sun's production (the signed
  power sensor of the export stop automation, with one battery only), or else
  by 80 % of the power asked for. The main fuse's phase sensors have no sign
  and prove nothing.
- A finding that can't be judged any more (14 days without a new failure,
  another sensor or sign setting, a doubted sign, an unsupported action) is
  dropped with `PushNotifier.forget()`: never push "over" without proof. It
  only informs: it never changes the plan or a command.

## Tests and validation

On Windows run the suite with `../ha-dev/run_tests_windows.ps1 battmind
[pytest args]`; the Docker run `../ha-dev/dev.ps1 test battmind [pytest args]`
is the reference, and in the devcontainer `python -m pytest` works directly.
Run the focused test file(s) first, then the full suite when practical. Do not
create the venv on a network drive; it installs extremely slowly. Tests must
not depend on the run being slow: wait for real conditions or real time, not a
fixed number of `sleep(0)` yields. `tests/conftest.py` has `async_advance()`
for timers. When calling the test venv's Python directly, put
`../ha-dev/windows` (shims) on `PYTHONPATH`. Test the PyScript import with
`../ha-dev/dev.ps1 import-legacy` before adding the integration.

The four switches whose default was changed to on (`DEFAULT_ON_SWITCHES` in `tests/engine_helpers.py`; other switches that were
always on are not pinned) are pinned off by `snapshot()` under
the settings of a test, so a test that does not set them keeps the plan and the measurements it locks. A test of one of them
sets it; a test of the default behaviour asks for `features_off=False`, and the plain `SWITCH_SETTINGS[...]["default"]` asserts
stay. The reference scenarios (`tests/test_reference_scenarios.py`) are the exception: they run with `features_off=False` and lock
what a new installation plans. With no measurements none of the four moves them (`forecast_error_reserve` would, and is off by default), so when a
default changes, measure each default-on switch alone before taking new values over, and
write the reason next to `EXPECTED`.

Home Assistant version for tests (user decision): tests always run against the
newest released Home Assistant Core, not the production installation's version
and not the `hacs.json` minimum (that minimum is a separate decision).
`requirements_test.txt` pins `pytest-homeassistant` (the test package Home
Assistant publishes from core; its version equals the Core version, e.g.
`pytest-homeassistant==2026.12.0`) and `home-assistant-frontend` to the exact
version that Core release pins (`homeassistant/components/frontend/manifest.json`
at the release tag). The old `pytest-homeassistant-custom-component` is no
longer maintained; do not use it. When a newer Core release exists, bump both
pins in Cable Juice Planner, BattMind and Degree Dealer together (they share the
`ha-dev` test venv), run each full suite once, and fix or report what fails. If
you notice the pins lag the newest release, say so and propose the bump.

Keep test runs short (user decision). While fixing, run only the test files
that cover the change; the Windows runner picks the number of workers (`'-n' '0'`
only for debugging or one small file). After a failure rerun only what failed,
by test id (`file::test`; `--lf` works in the devcontainer, not in the Windows
runner), `-x` to stop at the first failure. Run the full
suite once, after the last change and before reporting the task done: not
after every fix or review round, and in a multi-agent task only once, by the
main agent, not by each subagent. `--durations=25` shows the slowest tests.

**Writing tests (user decision): tests must be fast.**

- **No real waiting.** A test never sits out a production wait (retry,
  debounce, sample or settle interval, timeout): keep the wait a module
  constant that is read when the code runs and shorten it in the test with
  `monkeypatch`/`patch`, or advance the timers (`async_advance()`). Shorten
  every wait on the tested path, not only the first, and never the production
  value. Waiting for a real condition (a worker thread, a short polling loop)
  is fine. At a start with a missing or unavailable entity the integration
  waits 2 minutes; tests must not: `no_startup_waits` in `tests/conftest.py`
  sets the waits to 0, and a test of the wait itself sets the real value back.
- **Cheapest level** that proves the behavior: a pure function or one engine job
  before a loaded config entry; load an entry only for what needs Home
  Assistant.
- **Only the work the assertions need:** no extra simulated hours, planner runs,
  dashboard renders or entry reloads. Parametrize over languages or variants
  only where each can fail on its own.
- **Speed never costs coverage:** don't delete or weaken a test or an assertion
  to save time, and don't mock away the code under test. Removing tests is the
  user's decision.
- **Measure** new or changed tests with `--durations=10`. A test over 5 seconds
  needs a reason (it really computes that much); otherwise find what it waits
  for or repeats. About the same round time on every run points to a wait or a
  timeout.

The devcontainer, the Windows venv and its shims, debugging in one process
(`'-n' '0'`), the pinned test dependencies, and where the ha-dev seed and
simulator data live: `docs/development/testing.md`.

The GitHub validation workflow runs Home Assistant `hassfest` and the HACS
integration validation action. Run the relevant checks when available for
changes to integration metadata, translations, or HACS structure. Do not claim
a check passed unless it was actually run. Ruff runs in CI for errors only
(`F` and `E9`, pinned version). Don't introduce a formatter, more rules or
automatic rewrites; follow the existing style.

Versioned GitHub actions are pinned to a commit SHA with the version in a comment; Dependabot
(`.github/dependabot.yml`, weekly, to `develop`) updates them. `hacs/action@main` and
`home-assistant/actions/hassfest@master` deliberately follow the newest, and CI has no type checker (user decision).

Coverage gate (user decision): the `pytest` job fails under `--cov-fail-under` (see `docs/development/testing.md`). Lower it
only as a user decision, never to get a change through; raise it when coverage has grown. `.github/workflows/newest-ha.yml`
tests `develop` weekly against the newest Home Assistant; it warns and does not block `develop`.

## Before finishing a change

1. Review the diff and confirm it contains only intended changes.
2. Run the focused tests; run the full pytest suite for shared/core behavior
   changes when practical.
3. After the last change, run Ruff as CI does (the `ruff` job in
   `.github/workflows/tests.yml`), from the repository root with the shared test
   venv's Python (`docs/development/testing.md`):
   `python -m ruff check --select F,E9 --target-version py314 .`
   Do not use `--fix`. `python -m ruff --version` must match the version the
   workflow pins; if Ruff is missing or differs, say so and do not report the
   check as passed.
4. Run relevant Home Assistant/HACS validation for metadata or packaging
   changes, if available.
5. Check translations, documentation, and compatibility requirements above,
   and that the AI setup prompt in `docs/ai-setup.md` is still right.
6. Report which checks ran and their results, and disclose any validation that
   could not be run.

## Lessons learned

When a command or approach fails because of something specific to this repository and you find out why, add one short line here (problem -> solution) so it does not happen again. This file is public: no secrets, personal data, local paths or host details. Ask first if you are unsure. Workspace and tooling lessons belong in the workspace root AGENTS.md, not here.
