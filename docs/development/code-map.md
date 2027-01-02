# Code map

For contributors and coding agents. Linked from `AGENTS.md`.

```text
custom_components/battmind/             The HA integration (HACS payload)
├── __init__.py                          Integration setup and platform forwarding (`services.py`: the actions)
├── llm_control/                         Changing AI tools (second API, BattMind (may make changes)): previews, single-use codes bound to the values, target and actor, permission per entity, rate limit, read back, rollback, change log; registered and removed like llm_tools/; `api.py` (registration), `preview.py`, `apply.py`
├── llm_tools/                           Read-only AI lookup tools (Home Assistant's LLM API): registered when a battery entry is set up and removed only when the last battery entry is removed; the four tools, their pure helpers (exact `cheapest_run()`, hourly plan rows, savings) and `utils/flexible.real_time()` for UTC; `api.py` (registration), `data.py` (what is read), `tools.py`
├── diagnostics.py                       Diagnostics download, the same anonymised data as the debug export, without the databases
├── coordinator/                         Shared data (`data.py`, and `statistics.py`: what is read from the recorder), updates, events, and lifecycle
│   ├── coordinator.py / lifecycle.py    The class (only light work on the event loop: it collects a `Snapshot` and sends the calculation to a worker thread); setup, startup and unload
│   ├── constants.py                     Timings and keys shared by the coordinator modules
│   ├── what_if.py                       The what-if view: its inputs, running and stopping a simulation, the published result
│   ├── automation_test.py               Runs the test of the user's automation step by step
│   ├── battery_hold.py                  `battmind.hold_battery`: the job that holds or releases the battery, and the timer of the first expiry
│   ├── extra_consumption.py / holiday.py  The values of a period of extra consumption and its end; the switch of holiday mode
│   ├── history_import.py                The import of hours into the charging history: stored and read back before it is shown
│   ├── problems.py                      The problem sensor: collects the answers of the existing checks (`management/problems.py`), reads only
│   ├── control_state.py                 The state of the changing AI tools: pending previews (single use, 5 minutes), the rate limit (10 applied changes per hour), the per-battery lock and the change log (in memory, the last 50); no import of llm_control, so the coordinator never needs it
│   ├── flexible/                        A flexible load at run time (see below)
│   ├── grid_limit.py                    The main fuse limit (sensor `grid_charge_limit`): `GridPool` calculates every battery together (`allocate()`) from the main fuse entry's phase sensors (`utils/site.py`) and Cable Juice Planner's share (`utils/cjp.py`); `GridChargeLimiter` per battery reads its power and action, publishes, and counts the time grid charging is held at 0 for the plan check (`held_seconds()` → `Snapshot.fuse_held`); the rules are in `utils/grid_limit/`; `read_phases()` is the one rule for reading the phase sensors (the pool and the site's entities); the pool tells the site (`SIGNAL_SITE_REFRESH`) after every calculation
│   ├── price_trigger.py                 Judges a changed price sensor of the provider on a copy of the provider (the trial, nothing stored); reads the prices again (the same read as the scheduled one) only when the trial changes them without losing a planned hour; plans only when the combined prices the last successful plan used changed; capped at one plan per 5 minutes from this trigger; usable is asked again under the job lock, and a check that repeats the same entities is skipped only when the stored prices, the plan and the hour are the same (listener and wiring in `events.py`, pure state machine tested with fakes in `tests/test_price_trigger.py`, the real coordinator in `tests/test_price_trigger_loaded.py`)
│   ├── following.py                     What `battery_not_following` judges now (the action, the power asked for, the battery, sun and house), read from the states once a minute; None when nothing may be judged
│   └── site.py                          The main fuse's runtime object (`BattMindSite`, the site entry's `runtime_data`): observes only (phase sensors, the pool's batteries and their power, the grid-available sensor for island operation, CJP's house current and cars' power), keeps `SiteValues` and tells its sensors (`SIGNAL_SITE_VALUES`) only when a shown value changed
├── config_flow.py / flow/               Setup/options flow, pages (`pages.py`, and `pages_prices.py`, `pages_solar.py`), and schemas; the first menu (battery or main fuse) is in `flow/entry.py`
│   ├── entry.py / options.py            The config flow (first setup, restore of a backup, import of legacy data) and the options flow
│   ├── schema.py                        Selectors, schema building and validation of the pages
│   ├── detection.py                     Suggests the battery sign and what the house consumption includes, from the recorder (nothing is saved here)
│   ├── energy_prefs.py                  Suggests power sensors and the battery size from the Energy dashboard (nothing is saved here)
│   ├── flexible.py                      The form of a flexible load (see below)
│   └── site.py                          The main fuse entry's page and options flow (pre-filled from Cable Juice Planner's site)
├── const/                               Configuration, settings, and signal constants (`base.py`, `config.py`, `settings.py`, `signals.py`, `flexible.py`)
│   └── site.py                          The main fuse entry (`data.site`): its fields, defaults, priorities, update signals and the keys and statuses of its own sensors; Cable Juice Planner reads the option keys
├── engine/                              Planning and battery analysis
│   ├── engine.py / planning.py          Calculation orchestration
│   ├── optimizer/                       The optimiser: `models.py`, `step.py` (one hour), `rules.py` (age, storm, discharge taper), `level_target.py`, `solver.py`, `explain.py`
│   ├── planner/                         Charge/discharge decisions
│   │   ├── planner.py                   The charging plan, the port of the PyScript function
│   │   ├── charging.py / charging_flow.py  Helpers of the plan: solar, available kWh, adding charge hours; the prediction of the battery level
│   │   ├── overview.py                  The overview of the plan as markdown
│   │   ├── _helpers.py                  Helpers of the plan and the overview
│   │   └── future/                      Future-period planning rules and context: `future.py` (all rules), `charge_rules.py`, `discharge_rules.py`, `selling.py`, `solar.py`, `optimizer.py` (the shadow plan and the optimiser's plan), `context.py` and `support.py` (what the rules share)
│   ├── whatif/                          What-if simulator: `engine_part.py` (the calculation), `annual.py` (a module's year), `replay.py` (the planner on the history), `charts.py`, `view/` (what the page shows)
│   │   └── view/                        `view.py` (puts it together), `modules.py` (payback, comparison of battery modules), `series.py` (the months, numbers and words)
│   ├── plan_value.py                    Why a day has no grid charging, and what a kWh in the battery is worth (attribute `stored_kwh_value`): read off the finished plan with the optimiser's own tables (`optimizer/` `Rerun`, `Solved`), never changes it; not in the what-if replay
│   ├── pricing.py                       Price helpers, incl. `sell_value()`
│   ├── storm.py / storm_warning.py      Storm warning: pure rules (window, need, level per hour) and the engine part (snapshot alert and gust forecast, the windows of both joined, floors, status, the rules' fix)
│   ├── live_status.py                   The window of the live notification: the grid charging or sale periods in a row from the one going on (end, level now, end level from the plan); reported in `JobResult.live`, sent by the notifier
│   ├── live_values.py                   The values for other consumers: the x cheapest / dearest hours of the day (real prices only), the price of the power used now and the flexible solar surplus (settings left out of the plan hash; the entities enforce how long a value counts)
│   ├── appliance_advice.py              Start an appliance now or wait: the plan followed with and without a run (the optimiser's own model and tables), `AppliancePlan` (a snapshot the action and the AI tool also ask, in another thread), sensor `appliance_advice`; never changes the plan. No advice while the battery does something else than the plan (`_appliance_blocked()`; `Snapshot.battery_faults` from `coordinator/problems.py`)
│   ├── export_stop.py                   The export stop at negative sell prices (binary sensor `export_stop`, switch `export_stop_enabled`): the real sell price of the period going on from the provider, the hours with a stop in `analysis_db["export_stop"]` (left out of the solar history and the solar correction); the pure rules are in `utils/export_stop.py`, published with the live values, not part of the plan
│   ├── reserve.py                       The reserve for the house that follows the consumption forecast's error (switch `forecast_error_reserve`): the need of the next 12 hours, the level, `usage_reserve_level()`
│   ├── solar_correction.py              The solar forecast correction (switch `solar_forecast_correction`, setup option `solar_export_limited`): the hourly measuring, the factor and what is published; the rules are in `utils/solar_correction.py`
│   ├── solar_caution.py                 The caution with the solar forecast (switch `solar_forecast_caution`): the cautious `total` of `solar_prediction_db` (`total_normal` is without it, only there with the switch on; what is measured reads that one; `house_left` is the part of the house's use the cautious sun does not cover in an hour it leaves without a surplus) and what is published (attribute `solar_caution`); the rules are in `utils/solar_caution.py`, tests in `tests/test_solar_caution.py`
│   ├── full_charge.py                   Full charge: last full charge detection, due state and deadline, requirement for the rules and the optimiser
│   ├── level_target.py                  Battery level target (switch `level_target`): the time of every day of the plan (clock changes, real prices), the plan without it for the extra cost, the rules' fix, the overview lines and the attribute `level_target`; the DP is `optimizer/` `_optimize_targets()`, the rules' `enforce_level_target()`
│   ├── grid_hours.py                    Quiet hours and the hours the user chooses: the decision per plan hour (asked in `utils/grid_hours.py`), the chosen hours booked before the rules, the closed hours a storm or a target may use (`release_hours()`), the sales of the rules a chosen hour would buy back (`grid_hours_sales()`), whether a failed calculation ends a charge at once (`closed_hour_now()`), what is told (attribute `grid_hours`, overview, notification)
│   ├── extra_consumption.py             Extra consumption for a period (kW or % from/until): the extra per hour of the plan, the solar surplus it takes, the hours kept out of the history (`analysis_db["extra_consumption"]`), the price difference to the optimiser's plan for the normal use and the table of sensor `extra_consumption`; the fields are filled in and cleared in `coordinator/extra_consumption.py`
│   ├── frozen_consumption.py            Hours in which the house consumption sensor stood still (6 hours or more): found in the buffer at the hour end, kept in `analysis_db["frozen_consumption"]`, left out where the history is read (`learned_rows()`, which also leaves out the holiday hours)
│   ├── holiday.py                       Holiday mode: the periods of the switch (`analysis_db["holiday"]`), the hours they cover that are kept out of the learned consumption, the 48 hour correction (neutral while off), the home again judgment from the hours stored with the open period (its `watch`; `holiday_check` of the action sensor), the merge of the periods at a restore and the storm buffer's last measured days; `coordinator/holiday.py` runs the sync when the switch changes
│   ├── diagnostics.py                   Engine debug information
│   ├── energy/                          Price, solar, forecast, and energy inputs
│   │   ├── energy.py / forecast.py      Power measurements and the hourly databases; the weather and solar forecast
│   │   └── price.py / solar.py          The price of the energy in the battery; local (solar) energy, each with its database
│   ├── history/                         Recorder queries and stored history
│   │   ├── history.py / queries.py      The charging history and the cost of the energy in the battery
│   │   ├── storage.py                   Loads, saves and recalculates the charging history
│   │   └── imported.py                  The hours imported from a CSV file: kept in `analysis_db["imported_history"]`, never in `charging_history_db` (only the history table and the export read them, so the battery price, the analysis and the plan can't), and the rows of the CSV export
│   ├── analysis/                        Results, recording, and published analysis
│   │   ├── analysis.py / recording.py   What the battery earned and how well it was planned; the recording of hours, days, prices and plans
│   │   ├── publishing.py / helpers.py   The entity states; constants and pure functions
│   │   ├── score.py                     The hindsight score: the best plan of a day, `day_score()`
│   │   ├── forecast_errors.py           The errors of the consumption and price forecasts
│   │   ├── plan_check.py                Plan vs reality: observation only, stored in `analysis_db["plan_check"]`
│   │   ├── reasons.py                   The Reason column of the hindsight score: the dearest hours and what happened,
│   │   │                                calculated over the next day from `analysis_db["why_work"]`
│   │   ├── month_bill.py                The expected bill of the month: records `day["bill"]` (the grid bill of all the house meter measures), publishes sensor `month_bill`; reads `plan_grid_costs` of the plan and is never read by it. `month_bill_backfill()` makes the bills of days without one from the hourly statistics once (marker `analysis_db["bill_backfilled"]`, `"statistics"` in the bill; `coordinator/data.py start_history_backfills()` reads them). A day without an entry in `days` (after a restored backup) has its bill in `analysis_db["bill_days"]`; a restore drops only that marker, never `backfilled`
│   │   └── self_use.py                  Pure: a closed day against plain self-use on the rows of the score (`replay_day`), and the
│   │                                    energy difference carried from day to day (`carried_value`); `day["self_use"]` / `day["no_self_use"]`
│   ├── automation_test.py               Test of the user's automation: step verdicts, held action, markdown result
│   │                                    (the runner is `coordinator/automation_test.py`; the held action ends in `planning.py`)
│   ├── battery_hold.py                  Holds for another consumer (`battmind.hold_battery`): the published action while held, the reasons, the expiry (the job is `coordinator/battery_hold.py`)
│   └── battery.py / state.py            Battery model and planning state
├── prices/                              Price providers; CombinedPriceProvider (`combined.py`) is the only entry point, `base.py` what the providers share
│   ├── energidataservice.py / stromligning.py  The Energi Data Service and Strømligning providers
│   ├── factory.py / availability.py     Builds the provider of the configured entities; which providers can be chosen in a country
│   ├── currency.py                      The currency of the price sensors and `prices.price_scale`; the checks of a chosen price sensor
│   ├── dashboard.py                     Which configured price entity stands in for the template's
│   ├── spread.py                        Pure: the sell price against the buy price over today's real hours (`sell_price_near_buy`): near-buy verdict with hysteresis (20 hours, clear at 50 %)
│   ├── energypriceforecast.py           Energy Price Forecast: buy = its retail sensor, sell = its wholesale sensor
│   ├── spotprices.py                    Spot Forecast, Elprisprognos, Wattcast: wholesale prices, buy = spot × (1 + VAT) + surcharge
│   ├── spot_rows.py                     Pure row parsers of the three (the same file in both repositories)
│   ├── publishedprices.py               EPEX Spot, GE-Spot, Octopus Energy, Nord Pool: the user's own published prices, no forecast
│   ├── published_rows.py                Pure row parsers of the first three (the same file in both repositories)
│   ├── intervals.py                     The common price interval of the providers (hourly, 15 minutes) and the slots on it
│   ├── verification.py                  The self test of each price provider on its own prices (the same file in both repositories)
│   └── chart_rows.py                    The prices of the plan per price period for the price chart of every provider (the same file in both repositories)
├── management/                          Storage, backups, dashboard, and blueprint setup
│   ├── storage.py / backup.py           Storage of the databases; export and import of an entry
│   ├── what_if_request.py / what_if_storage.py  The checked inputs of a what-if simulation; the last result, kept over restarts
│   ├── blueprint_install.py / automation_inputs.py  Installs the bundled blueprints; which actions of the blueprint automation have steps (read, never written)
│   ├── dependency_checks.py             Repairs for disabled or missing Strømligning, Solcast and Energy Price Forecast sensors
│   ├── health_checks/                   HealthWatcher (`watcher.py`): the health repairs of an entry (sensors, units, value scale, prices, plan, frozen consumption): `units.py`, `consumption.py`, `automation.py`, `following.py`, `export.py`; `common.py`: what the checks share
│   ├── dashboard_build/                 The dashboard of a battery (see below)
│   ├── debug_export/                    The debug export: `recorder.py`, `redactor.py`, `export.py`
│   ├── problems.py                      Pure: the list of problems of the problem sensor (keys, delays, what a restart keeps); fed by `coordinator/problems.py`, which asks the repairs, the push conditions, the last calculation and the main fuse
│   ├── downloads.py                     The signed link and the view that serves an exported file (debug export, history as CSV). `admin_only` is for a file that is not anonymised. The same file as in Cable Juice Planner, apart from its first line
│   ├── history_files.py                 The history as CSV: the export files in `battmind_history/` and their notification; the import (dry run, backup, report; stored and read back, or taken back, in `coordinator/history_import.py`) for the service and the options flow; `history_lock()`: one export or import per entry, which the unload and the removal wait for, with a limit (`async_close_history()` in `coordinator/history_import.py`)
│   ├── export_watch.py                  Pure: the timing of `export_stop_not_working` (raise after 15 minutes above the limit, clear after 15 minutes at or below it with the stop on and the sun above the limit; a stop off up to 3 minutes keeps the timing)
│   ├── follow_watch.py                  Pure: when the battery does not do the grid charge or sale going on, and when it does again (repair `battery_not_following`: 5 minutes to settle, 15 minutes of samples, cleared after 3)
│   ├── frontend.py                      The dashboard cards: served from a static path, one extra module URL for all entries (hash in the URL), removed with the last entry
│   ├── sign_check.py                    Pure: the sign of the battery power against the battery level over the last 48 hours (repairs `battery_sign_wrong` and `battery_power_unsigned`), with the rule of `flow/detection.py`
│   ├── value_checks.py                  Pure checks of sensor values in the wrong scale (shared with Cable Juice Planner)
│   ├── action_store.py                  The last published action, kept over restarts so a forced mode can still be ended (own store `.action`)
│   ├── hour_choice_store.py             The hours the user has chosen (own store `.chosen_hours`), written and read by `coordinator/grid_hours.py`
│   └── notifier.py                      Push notifications to the chosen notify services: conditions, debounce, once, daily summary, the live notification (own store `.notices`)
├── frontend/                            The dashboard cards (`battmind-cards.js`): one JavaScript module, no build step; served and loaded by `management/frontend.py`
├── utils/                               Shared codecs, formatting, and calculations
│   ├── helpers.py / formatting.py / codec.py  Pure helpers, emoji and text formatting, lossless JSON of the databases
│   ├── power.py                         Window calculations on the buffered recorder data
│   ├── taper.py / discharge_taper.py    Charging power that falls near full, discharging power that falls at a low level, both measured
│   ├── efficiency.py                    Battery efficiency by power, configured or measured
│   ├── solar_correction.py / solar_caution.py  The pure rules of the solar forecast's correction and caution
│   ├── export_stop.py                   The pure rules of the export stop
│   ├── solcast.py                       The names of the Solcast sensors
│   ├── energy_dashboard.py              The Energy dashboard's sources in the format before Home Assistant 2027.1, also from the newer one (byte-identical with Cable Juice Planner, test `tests/test_energy_dashboard.py` too)
│   ├── solar_forecast.py                Forecast.Solar / Helios Forecast energy platform -> hourly solar rows (shared with Cable Juice Planner)
│   ├── month_bill.py                    Pure: the bill of a day, the usual day (weights, weekends, spread) and the month (known + planned + estimated, range)
│   ├── storm_gusts.py                   Pure: the storm of a forecast's wind gusts (units, hours, hysteresis, what counts when a forecast is lost; state in `analysis_db["storm_gusts"]`)
│   ├── weather_gusts.py                 Reads the gusts of a weather entity's hourly forecast; never raises (the coordinator decides when, `_async_storm_gusts()`)
│   ├── solar_sources.py                 The solar forecast sources, which are confirmed, and the facts of the dashboard's check (shared)
│   ├── consumption_history.py           The rows of an hour's consumption history the forecast reads: the same weekday's from 4 of them, else every day's (`weekday_rows()`; byte-identical with Cable Juice Planner, test `tests/test_consumption_history.py` too)
│   ├── history_csv.py                   Pure: the columns of the history CSV files, how they are written per language, and the strict reading of a file (`parse_history()`: every problem with its line); the format for users is `docs/history-csv.md`, whose examples are tested
│   ├── forecast_metrics.py              The consumption forecast measures (error, RMSE, the naive baselines, skill) and the pure-forecast backtest (`backtest()`), stdlib only: the same file in both repositories (`tests/test_forecast_metrics.py`)
│   ├── base_load.py                     Pure: the constant use of the house at night (the median of the nights' 3 lowest hours) and its cost; published as `base_load` of the analysis sensor, display only
│   ├── standby.py                       The standby use of the battery system, measured at rest at the minimum level with a draw on the power sensor (`analysis_db["standby"]`, always; shown on the analysis page; the plan takes it from the battery only with the switch `standby_drain_in_plan`: `engine/battery.py` `standby_in_plan()`, `OptimizerConfig.standby_drain`, `charging_flow.py`)
│   ├── grid_limit/                      The main fuse limit's pure rules (`models.py`, `draw.py`, `allocate.py`): phase readings, room per phase, cut at once, raise slowly, minimum hold (`next_limit()`); several batteries together, split by charge power (`allocate()`); what the batteries' and the cars' own sensors show before the meter (`_risen()`, `cars_unshown()`, and `share_unshown()` by the cars' share, alone with an older Cable Juice Planner or a car whose draw is not known)
│   ├── site.py                          The main fuse entry's options (`site_options()`, `protected_site()`): None when it is missing, disabled or not protected; and what its sensors show, pure (`site_values()` → `SiteValues`: status, current per phase, what is left, load, batteries)
│   ├── cjp.py                           Cable Juice Planner: its chargers, its site's options to pre-fill the main fuse (`cjp_site_options()`) its house current and the power its cars are given for the main fuse's sensors (`cjp_house_current()`, `cjp_cars_allocated()`), the cars' share for the home batteries (`cjp_battery_share(priority)`, CJP's `CJPSite.home_battery_share(priority)`), what each car draws (`cjp_cars_draw()`, CJP's optional `CJPSite.cars_draw()`), and whether it is still to be loaded (`cjp_loading()`)
│   └── capacity.py                      Battery capacity bounds measured from the battery power and level (`analysis_db["capacity"]`, always); the plan counts on them only through `battery_size_used()` in `engine/battery.py` with the switch `learn_battery_capacity`
├── sensor.py / number.py / switch.py    Main HA entity platforms
├── select.py / button.py / text.py      Other HA entity platforms (and `binary_sensor.py`: what needs attention, the cheapest and dearest hours, the export stop)
├── datetime.py                          The start and end of a period of extra consumption
├── time.py                              The times of day: the battery level target and the quiet hours
├── entity.py / repairs.py               Shared entity base and repair flows
├── translations/ texts/                 HA strings and user-facing descriptions
├── dashboard/ blueprints/               Bundled dashboard and automation blueprints (battery control, relay by price, solar surplus switch)
│   └── dashboard/price_chart.yaml       The one price chart, the same for every price integration
└── manifest.json                        HA integration metadata

tests/                                   Pytest suite
├── conftest.py                          Shared fixtures and simulated HA entities
├── *_helpers.py                         What several test files of one subject share (engine, planner, health, grid_limit, flexible, dashboard); one that asserts is registered in conftest.py
├── test_engine.py / test_engine_*.py    Engine: battery, consumption, control, planner, prices, solar
├── test_planner_rules.py / test_planner_overview.py / test_optimizer.py  The planning rules, the overview and the optimiser
├── test_what_if_engine.py / test_what_if_annual.py / test_what_if_modules.py / test_what_if_solar.py / test_what_if_dashboard.py  The what-if simulator: calculation, annual figures, battery modules, solar, its page
├── test_reference_scenarios.py          Whole plans of realistic days locked to their result (actions, kWh, totals, what is executed per quarter): a planner change shows here and is taken over on purpose
├── test_quarter_charging.py             15 minute prices: hours chosen on hourly averages, charged in their cheapest quarters that have not ended, a session runs in its own period, a run at every quarter start, the period going on takes only what is left of it, the periods published with their ends
├── test_price_chart_marks.py           The price chart's charge and sale marks over their own price period (its JavaScript run in Node)
├── test_solar_optimizer.py / test_efficiency.py  Solar and efficiency calculations
├── test_storm_gusts.py                  The storm from forecast wind gusts: the rules, with a warning, the plan, the reading, the settings page, the repair
├── test_problems.py                    The problem sensor: delays, restart, every repair and push condition classified, the entity, the dashboard card
├── test_month_bill_statistics.py       The bills made from the hourly statistics: the hours that count, the sell prices of the past, when they are read and tried again
├── test_month_bill.py                  The expected bill of the month: a day's bill, the usual day, missing data, clock changes, a backtest on synthetic months, the sensor, the card
├── test_live_status.py                  The live notification: the window of the plan, the notifier (start, update, removal, restart, late phone), the option
├── test_live_values.py / test_live_entities.py  Values for other consumers: hours from real prices only, DST days, price now shares, surplus and battery reserve, missing data; the entities follow the clock and expire
├── test_appliance_advice.py            What a run costs (sun, battery, grid, limits), when there is no advice, 15-minute prices, clock changes, the error against plans made again (`APPLIANCE_SEEDS` measures more), the same plan without it, the sensor and the action
├── test_export_stop.py / test_export_stop_entity.py  The export stop: the order of the checks, real vs forecast vs missing prices, the threshold, fixed price, a planned sale, the hours left out of the solar history and correction; the entity off at its period's end and unavailable after valid_until
├── test_eds_tariff_fallback.py / test_eds_tariff_schedule.py / test_eds_outage_readers.py  Energi Data Service reads without their tariffs: the judgement against the kept prices, the memory and its restart, the drop limit and the logs (fallback); the scheduled read and the price database (schedule); the separate and raw sell sensors and the export stop (outage readers)
├── test_discharge_taper.py              The discharging power at a low battery level: the EMA per band, the judgement, the trend below the measured bands, the energy of an hour, what teaches it (proven sale hours only), the switch, the plan (optimiser and the rules' cut pass)
├── test_extra_consumption.py            Extra consumption for a period: the period, the fields filled in, the plan, the solar surplus, the table, the price difference, the history, backfill, correction and forecast score left out, the entities, the end and the backup
├── test_holiday.py / test_holiday_switch.py / test_holiday_home.py  Holiday mode: the periods, the hours kept out, the correction (neutral while off), the new-installation plan, the switch saved to the store and left out of a restore, the sync before the startup backfill, the home again judgment (a simulated house, hour by hour), the restore merge, the storm buffer and the retention
├── test_consumption_history.py          The weekday rows of the consumption forecast (shared with Cable Juice Planner); the plan, correction and solar surplus that read them are in test_engine_consumption.py, the 15 -> 56 days upgrade in test_backup.py
├── test_forecast_metrics.py             The measures and the backtest of the forecast: known numbers, skill and missing data, rows never in their own forecast, DST rows
├── test_forecast_backtest.py            The backtest in the analysis: once a day, published as the pure forecast, stored backups, the dashboard table
├── test_frozen_consumption.py           Hours with a house consumption that stood still: the stretches, the readers, the first hours, enough days left, the 48 hour correction
├── test_sign_check.py                   The sign of the battery power after the setup: the verdict, the repair and its store, the main fuse
├── test_follow_watch.py                 `battery_not_following`: the timing, what is never judged, the coordinator's reading, the repair, its store and push
├── test_base_load.py                    The base load: nights, hours left out, unknown instead of 0, what is published, the dashboard card in every language
├── test_standby.py                      The standby use: windows at rest at the minimum level, gaps, sign, windows across an hour end, the day value and the EMA, the hour end and what is published
├── test_standby_drain.py                The standby use in the plan: the switch and its conditions, the drain in step_hour() (spare sun first, bought with a grid charge, from the battery, bought at the minimum; room left by a sale; skipped where a measured curve holds it; no top-up under 0.1 kWh), full charge still reached, the bill item and overview row, the optimiser's table read between its grid levels, the level forecast, the storm level, republish and replan, never in the what-if
├── test_plan_value.py                   Why nothing is charged and the value of a stored kWh: the tables followed again against a fresh plan, figures by hand, every reason, missing data, the same plan without it
├── test_level_target.py / test_level_target_optimizer.py  Battery level target: the time (minutes, clock changes, passed), the whole plan and the battery run through a night on its actions, off is the same plan, the extra cost by hand, the entities; the optimiser against every possible plan
├── test_grid_hours.py / test_grid_hours_ha.py  Quiet hours and chosen hours: the decision, off is the plan without it, each priority, the live control, clock changes, prices missing; the action, the selects and buttons, the store, the backup
├── test_capacity.py                     Measured capacity bounds (runs, bounds, restart, jumps) and the size the plan counts on (switch, efficiency sources, floor, hash)
├── test_site_sensors.py                 The main fuse's own sensors: the pure values and statuses (house, island operation), the entities with and without batteries, missing/stale/wrong-unit phase sensors, the protection off, writes only on change, unload and reload, names and icons in every language
├── test_grid_limit.py / test_grid_limit_allocate.py / test_grid_limit_draw.py / test_grid_limit_sensor.py / test_grid_limit_site.py  The main fuse limit: phase units, room per phase, cut and raise rules, minimum hold, stale data, several batteries (`allocate()`, ticks simulated), the main fuse entry and the battery's page, the sensor, the held time for the plan check and the cars' share; the blueprint part is in test_blueprint_automation.py
├── test_notifier.py / test_push_sources.py  Push notifications: states, debounce, delivery, restart; the sources (engine, health checks, start, options)
├── test_analysis.py / test_debug_states.py      Analysis and published state
├── test_self_use.py                                Savings against plain self-use: replay, carried level, days left out, months, card
├── test_hindsight_score.py                         Hindsight score: best plan, baseline, unscored days, real hourly prices
├── test_recorder_history.py             Recorder fallbacks for what-if data
├── test_recorder_attributes.py          Guard: every entity with extra state attributes has MATCH_ALL (or is listed as small), so the recorder never drops a state for its size
├── test_privacy_and_permissions.py      What the debug export removes and keeps; who may run the exports
├── test_failure_paths.py                Lost battery level, retried hour end, loss that can't be measured, failing calculation
├── test_restart_forced_mode.py          A forced mode from before a restart: stored, ended, never sent again
├── test_restart_gaps.py / test_action_recorder.py  Its other cases: data that can't be collected, no store, a stop of the automation test
├── test_config_flow.py / test_init.py           Setup and lifecycle
├── test_backup.py / test_debug_export.py        Persistence and export
├── test_history_csv.py / test_history_files.py  History as CSV: the format, the reading and the engine (what an import must not change; the examples of the docs page); the service, button, download, options flow, backup and failures
├── test_health_checks.py / test_health_*.py     Repairs: units, consumption, automation, following, export
├── test_dashboard.py / test_dashboard_*.py / test_blueprint_*.py  Dashboard and blueprint behavior
├── test_frontend_cards.py               The dashboard cards: one URL for all entries, the file served, the card file's regions, element names and text tables per language
├── test_frontend_js.py                  Runs the JavaScript tests in `tests/frontend/` with Node (skipped without Node; `CARDS_JS_RUNTIME`)
├── frontend/                            JavaScript tests of the dashboard cards (`README.md` there)
├── fixtures/                            Legacy PyScript config for the import tests
├── test_what_if_run.py / test_what_if_view.py / test_what_if_charts.py / test_what_if_persistence.py  The what-if view: inputs, run and stop, the values and charts shown, the stored result
├── test_plan_check.py / test_score_reasons.py / test_charging_history_correct.py  Did the battery do what was asked, why a day lost most, the last hours measured again
├── test_battery_price.py / test_interval_money.py / test_refund.py  The price of the energy in the battery, money per price interval, the refund
├── test_sale_reason_optimizer.py / test_max_age.py / test_full_charge.py / test_taper.py  The optimiser: why nothing is sold, the age of the energy, full charge, falling charging power
├── test_forecast_reserve.py / test_consumption_correction.py / test_stale_consumers.py / test_power_hold.py  The reserve for the forecast's error, the 48 hour correction, consumers that stop reporting, held states of a window
├── test_solar_correction.py / test_solar_day_text.py / test_solar_check.py / test_solar_forecast.py / test_solar_forecast_sources.py  The solar forecast: its correction, its words in the overview, its sources and their rows
├── test_storm.py / test_storm_plan.py / test_storm_entities.py  Storm warning: the rules, the whole plan, the entities and settings
├── test_automation_test.py / test_battery_hold.py / test_export_watch.py  The test of the user's automation, holding the battery, the export that does not stop
├── test_price*.py / test_prices.py      Prices: country, scale, intervals, spread, self test, the check of a changed price
├── test_spot_providers.py / test_published_*.py / test_energypriceforecast.py  The forecast providers and the providers of published prices
├── test_cjp_chargers.py                 The Cable Juice Planner chargers left out of the house consumption
├── test_flexible_plan.py / test_flexible_next_cost.py  Flexible loads: the pure plan, and the cost of the next run (the others are listed below)
├── test_detection.py / test_detection_flow.py / test_energy_prefs.py / test_flow_escapes.py  Setup: suggestions from the recorder and the Energy dashboard, pages that never trap the user
├── test_entity_id_change.py / test_storage_failsafe.py / test_dependency_checks.py / test_diagnostics.py  Renamed entities, corrupt databases, repairs of sensors, diagnostics
├── test_value_checks.py / test_value_history.py  Sensor values in the wrong scale, and their history from a real recorder
├── test_llm_tools.py / test_llm_control.py  The AI tools: read-only, and the ones that make changes
├── test_generated_presets.py / test_dst_regression.py / test_translation_parity.py  The generated chart presets; daylight saving; the same keys in every language
├── test_ai_setup.py / test_docs_site.py / test_tested_integrations.py / test_next_version.py  The AI prompt, the docs website, the docs against the code, the suggested release tag
└── debug_replay.py                      Debug/replay helper

docs/                                    User documentation and behavior details
docs/development/                        Contributor and agent reference (this folder)
.github/workflows/validate.yml           CI: hassfest and HACS validation
.github/workflows/release.yml            Attaches battmind.zip to published releases
.github/workflows/release-notes.yml      Draft release with notes written by Claude
.github/workflows/tests.yml / newest-ha.yml  CI: pytest and Ruff; the tests on the newest Home Assistant, compared with the pins
.github/workflows/delete-beta-releases.yml  Deletes beta releases
.github/next_version.py / check_version.py  Suggests the next release tag; fails on a version Home Assistant refuses
tools/gen_presets.py                     Generates the chart presets of the bundled cards from the dashboard template
.github/dependabot.yml                   Weekly pull requests (to develop) for newer pinned actions
SECURITY.md                              How to report a vulnerability privately
pytest.ini / requirements_test.txt       Pytest configuration and pinned test deps
```

Use this as a map, not an exhaustive inventory; check the current files before
editing.

Flexible loads (a separate config entry per load, `data["flexible_load"] = True`):

```text
custom_components/battmind/const/flexible.py      Entry type helpers (`is_flexible_entry`, `is_battery_entry`), option defaults and limits, entity keys, the update signal
custom_components/battmind/flow/flexible.py       The form for a flexible load and its options flow; the menu choice and prefix checks are in `flow/entry.py`
custom_components/battmind/utils/flexible/            Pure: the plan of a load (`plan_flexible()`): `models.py`, `timeline.py` (windows, real time), `solver.py`
custom_components/battmind/utils/flexible_options.py  Pure: normalises and checks the form, builds `FlexibleSettings`
custom_components/battmind/utils/flexible_power.py    Pure: the planned cost and energy of the remaining runs from the power, the prices and the real hours
custom_components/battmind/utils/flexible_overview.py  The flexible loads' section of the battery overview: the marker the planner writes, the lines from the loads' entities (read on the event loop; the module imports the Home Assistant time helper, so it is not pure)
custom_components/battmind/coordinator/flexible/      `BattMindFlexibleLoad` (`load.py`, with `storage.py`, `running.py`, `planning.py`, `common.py`): reads the battery entry's real prices, plans with `utils/flexible/` in the executor, counts run time and keeps it in `.storage/battmind.<entry id>.flexible`
custom_components/battmind/utils/flexible_fuse.py     Pure: the flexible loads under the main fuse (`FuseRules`): when a due load starts, when a running one is paused, what the batteries' starts and raises leave free (`reserved()`), and `slots_from_now()` (a load that was kept off is planned by the minute, not by the price period; `plan_held()` leaves that out where it would make the calculation too large)
custom_components/battmind/coordinator/flexible_fuse.py  `FlexibleFusePool` (`hass.data`, there only while a load has the option on): reads the main fuse entry, the phase sensors, the batteries (`GridPool.for_loads()`) and Cable Juice Planner's cars, and decides at every phase report and every 10 s; `LoadFuse` is each load's status, shown by `run_now`; `GridPool` passes `reserved` to `allocate()`
tests/test_flexible_fuse.py                       The rules: room, phases, one at a time, the reserve until the meter shows a load, overload order and times, no measurement, pause and claim
tests/test_flexible_fuse_runtime.py               The same with entities: plan and pause, restart, protection on and off, battery and cars, an older Cable Juice Planner, late and missed hours, option off
tests/test_flexible_fuse_simulation.py            Random houses in time (seeded): house, batteries, a car and loads, each sensor with its own delay, against the real pools; no start or raise beyond what was given (also two batteries, and a battery ahead of or behind a car), overloads over in time; busy houses with a late meter, a car plan that changes and batteries that discharge, take sun and charge in turn, where no battery with clear room is held for long (`BATTMIND_SIM_SEEDS`: how many houses; `KNOWN`: houses that once failed)
tests/test_flexible_fuse_shown.py                 The form and its checks, the dashboard row, the overview line and the texts in every language
tests/test_flexible_entry.py                      Menu, form, prefix rules, options flow, the CJP contract key
custom_components/battmind/management/dashboard_build/  Dashboard of a battery (`template.py`, `prune.py`, `flexible.py`, `render.py`, `setup.py`): the Lovelace YAML template and `render_dashboard()` (pure), the write of the dashboard file, `BattMindDashboard`, the reset and removal of the edited copy, the old-cards repair; the flexible loads' section of the settings view (`flexible_views()`: entity ids from the registry by unique id; `_flexible_entities()`: the tappable entity rows; `_flexible_content()`: the Markdown of the next run and the status), and the refresh when a flexible load is set up, unloaded, renamed or disabled (`async_refresh_flexible_dashboards()`, `async_listen_flexible_registry()`)
tests/test_flexible_dashboard.py                      The flexible section: none, one and two loads, power rows, prefixes, ids from the registry, Template renders with real states, status and reason codes (read from the planner's source), Read more names, the refresh and the listener
tests/test_flexible_power.py                      The power option, the planned cost and energy (pure and the autumn-day case)
custom_components/battmind/utils/level_guard.py   Pure: plausibility of the battery level reading (clamp of small overshoots, exact-0 hold, rate by power and size, 10 minute hold of shown time); used by `engine/battery.py` and `utils/power.py` `level_scan()` / `last_numeric(limits=)`
custom_components/battmind/utils/grid_hours.py    Pure: the one decision about grid charging in an hour (`hour_decision()`, `may_charge()`), the quiet clock hours, the chosen hours in UTC and their place in the plan
custom_components/battmind/coordinator/grid_hours.py  The action `choose_hours`, the selects and buttons: the hours of the plan that can be chosen, the store, forgetting an hour that is over
tests/test_level_guard.py                         The level rules (pure) and the level the plan, the published action and the automation test use (false zero, persistent zero, lost sensor, out of range, clamp, flapping, frozen sensor, DST, full-power sampling)
tests/test_flexible_overview.py                      The overview section: lines, the marker, the states, the refresh on change
tests/test_flexible_review_fixes.py                The review round: restore of a paused load, neutral state after resume, overview escaping and unknown states, signal, debug export
tests/test_flexible_planning_switch.py          The planning switch: on by default, off pauses the load (nothing planned or run, status paused), kept across restarts and reloads, on plans at once, the dashboard row
tests/test_flexible_runtime.py / test_flexible_hold.py / test_flexible_dst.py / test_flexible_planned_cost.py  Runtime: real prices only, battery reload, window reset, running entity, restart, removal, DST, diagnostics
```
