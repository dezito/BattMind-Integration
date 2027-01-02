# Entities and services

Back to the [README](https://github.com/dezito/BattMind-Integration/blob/main/README.md) · [Documentation index](README.md)

## Entities

The entity ids start with the prefix, here `battmind`.

### Settings (changed from the dashboard)

| Type | Entities |
|---|---|
| `switch` | Solar surplus charging, cheapest periods, fill up during cheapest period, most expensive periods, required before max level, discharge only at profit, prioritise discharging by energy cost, sell excess kWh, use midnight battery level, maximise profit, forced discharge of old kWh, optimise solar charging, negative prices, buy to sell, discharge before the sun, control the battery with the whole period optimisation, correct the price forecast, correct the solar forecast with measured production, [be cautious with the solar forecast](how-it-works.md#be-cautious-with-the-solar-forecast), choose the forecast type automatically, stop export at negative sell prices, [battery level target](rules/charging.md#-battery-level-target), [quiet hours](rules/charging.md#-quiet-hours) and *Charge anyway when needed* |
| `number` | Cheap price periods, increase for cheapest price / cheap periods, min. profit per kWh, min. total profit, min. kWh for export, max. hours for old kWh, recommended full charge every (days, 0 = off), target level of the [battery level target](rules/charging.md#-battery-level-target) (%), hours a storm warning without an end time covers (only with a storm warning entity chosen), [extra consumption](how-it-works.md#extra-consumption-for-a-period) (kW or %), [stop export when the sell price is below](actions.md#export-stop-at-negative-sell-prices) |
| `select` | Forecast type (average, EMA or trend); chosen hour and choice for the hour ([choose an hour](rules/charging.md#-choose-an-hour): what the button works on, not kept over a restart) |
| `text` | Exclude selling hours (e.g. `17,18,19`) |
| `datetime` | Extra consumption from and until (the [period](how-it-works.md#extra-consumption-for-a-period); cleared by itself when it has ended) |
| `time` | Ready by: when the [battery level target](rules/charging.md#-battery-level-target) has to be reached; [quiet hours](rules/charging.md#-quiet-hours) from and to |
| `button` | Force planning, export data (a [backup](https://github.com/dezito/BattMind-Integration/blob/main/README.md#backup-export-and-import-of-data)), export history as CSV (for a [spreadsheet](history-csv.md)), reset dashboard, reset extra consumption, use the choice for the hour, remove all [chosen hours](rules/charging.md#-choose-an-hour) |

The plan is recalculated 5 seconds after a setting is changed. The values are kept across restarts.

### Results

| Entity | Content |
|---|---|
| `sensor.battmind_powerwall_action` | What the battery should do now (see [How to control the home battery](https://github.com/dezito/BattMind-Integration/blob/main/README.md#how-to-control-the-home-battery)), the planned hours per action as [attributes](actions.md#sensors-and-attributes) |
| `sensor.battmind_current_charging_rule` | Current rule as text |
| `sensor.battmind_battery_level_needed` | Required battery level until the next charge (%) |
| `sensor.battmind_kwh_charged_by_solar` | kWh charged by solar (only with solar panels) |
| `sensor.battmind_storm_warning` | The status of the [storm warning](rules/storm.md) and the level it keeps as attributes (only with a storm warning entity, or a weather entity for its wind gusts, chosen) |
| `sensor.battmind_extra_consumption` | No period, planned or active; the hours of the [period of extra consumption](how-it-works.md#extra-consumption-for-a-period) with the normal and the new forecast, what the plan does and the price difference (`cost`), as attributes (`table` is shown on the dashboard) |
| `sensor.battmind_grid_charge_limit` | The most power the battery may take from the grid now (W), from the [main fuse](main-fuse.md) and the phase sensors; the max charging power while the protection is off. Why, the room per phase and the cars' share as attributes |
| `sensor.battmind_site_available_l1` … `l3`, `sensor.battmind_site_grid_l1` … `l3`, `sensor.battmind_site_house_l1` … `l3`, `sensor.battmind_site_status`, `sensor.battmind_site_load`, `sensor.battmind_site_members`, `sensor.battmind_site_allocated`, `sensor.battmind_site_cars_allocated`, `binary_sensor.battmind_site_islanded` | The [main fuse's own sensors](main-fuse.md#the-main-fuses-own-sensors) (on the device *BattMind – main fuse*, with the main fuse added): the current left and shown per phase (A), the status, the load of the busiest phase (%), the batteries behind the fuse and what they may take from the grid (W), the house's own current and the power Cable Juice Planner's cars are given (from its site), and whether the grid is gone (island operation). The numbers that need a phase sensor are unavailable without a fresh one |
| `binary_sensor.battmind_problem` | On while [something needs your attention](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention): a failed plan, a lost sensor, missing prices or a repair, with the list as attributes |
| `binary_sensor.<prefix>_run_now`, `sensor.<prefix>_next_start`, `sensor.<prefix>_remaining` | A [flexible load](flexible-load.md#the-entities) (an entry of its own, with its own prefix): on while the load should run, with the plan as attributes; when the next run starts; the run time still needed in the window (h); with a power set, `sensor.<prefix>_planned_cost` (monetary) and `sensor.<prefix>_planned_energy` (kWh) of the remaining planned runs. With *Wait for room under the main fuse* on, the `fuse_…` attributes of `run_now` say whether the load runs, waits or is paused, and why ([Under the main fuse](flexible-load.md#under-the-main-fuse)) |
| `sensor.battmind_last_full_charge` | When the battery last reached its maximum level (minus 1 %), the base of the [full charge](rules/charging.md#-full-charge) |
| `sensor.battmind_analysis` | Savings this month (in Home Assistant's currency); the analysis per month and day as attributes (used by the dashboard) |
| `sensor.battmind_month_bill` | What the electricity is [expected to cost this month](dashboard-analysis.md#expected-electricity-bill-this-month) (≈, in the currency of the prices), with its parts and a range as attributes. `number.battmind_month_fixed_cost` adds a fixed amount per month |
| `sensor.battmind_appliance_advice` | [Start an appliance now or wait](actions.md#start-an-appliance-now-or-wait): start now, wait or no advice, with the times, the costs and the sentence as attributes. Set with `number.battmind_appliance_run_hours`, `number.battmind_appliance_energy` (0, the default: no advice) and `number.battmind_appliance_within_hours` |
| `sensor.battmind_overview` | Overview and plan (markdown in the `overview` attribute) |
| `sensor.battmind_charging_history` | Charging history (markdown in the `history` attribute) |
| `sensor.battmind_emoji_description` | Emoji explanation (markdown in the `description` attribute) |

Large attributes (markdown, plans) are not stored in the recorder database.

## Services

| Service | Description |
|---|---|
| `battmind.enforce_planning` | Recalculate the plan now |
| `battmind.hold_battery` | Keep the battery from discharging for up to 60 minutes, for another consumer such as a heater on cheap grid power (see [hold the battery](actions.md#hold-the-battery-for-another-consumer)); open to every user, like `enforce_planning` |
| `battmind.choose_hours` | Charge from the grid in 1 to 24 hours of the plan, keep them free of it, or give them back to the plan (see [choose the hours](actions.md#choose-the-hours-to-charge-in)); open to every user, like `enforce_planning` |
| `battmind.recalc_charging_history_today` | Recalculate today's charging history |
| `battmind.debug_info` | Returns internal state for troubleshooting |
| `battmind.export_debug` | Save an anonymised debug file for a GitHub issue |
| `battmind.export_data` | Save a backup of data and settings (see [Backup](https://github.com/dezito/BattMind-Integration/blob/main/README.md#backup-export-and-import-of-data)) |
| `battmind.import_data` | Replace data and settings with a backup |
| `battmind.export_history` | Save the charging history and the daily economy as CSV files for a spreadsheet (see [History as CSV](history-csv.md)). The response has the file names and the number of rows |
| `battmind.import_history` | Add hours from a CSV file in `battmind_history` to the charging history. It only checks the file until `dry_run` is `false`. The response has the counts, the sums and the errors, and a `file_hash` that can be given to the import, so only the checked file is imported (see [Import a history](history-csv.md#import-a-history)) |

All services optionally take `config_entry_id` so they only affect one instance (`import_data`, `import_history` and `hold_battery` require it).

`recalc_charging_history_today`, `debug_info`, `export_debug`, `export_data`, `import_data`, `export_history` and
`import_history` require an administrator, and so do the buttons for export data, export debug info, export history as CSV
and reset dashboard. Automations can run them.
