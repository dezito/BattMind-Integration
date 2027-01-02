<img src="custom_components/battmind/brand/icon.png" alt="BattMind" width="128" align="right">

# BattMind🤵‍♂️🔋⚡ for Home Assistant

[![Version](https://img.shields.io/github/v/release/dezito/BattMind-Integration?style=flat-square&label=version&color=00B894)](https://github.com/dezito/BattMind-Integration/releases)
[![Home Assistant 2026.11+](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-18BCF2?style=flat-square&logo=homeassistant&logoColor=white)](https://www.home-assistant.io)
[![Validate](https://img.shields.io/github/actions/workflow/status/dezito/BattMind-Integration/validate.yml?branch=main&style=flat-square&label=validate)](https://github.com/dezito/BattMind-Integration/actions/workflows/validate.yml)
[![Tests](https://img.shields.io/github/actions/workflow/status/dezito/BattMind-Integration/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/dezito/BattMind-Integration/actions/workflows/tests.yml)
[![Last commit](https://img.shields.io/github/last-commit/dezito/BattMind-Integration?style=flat-square)](https://github.com/dezito/BattMind-Integration/commits)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5?style=flat-square)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=BattMind-Integration&category=integration)
[![License](https://img.shields.io/github/license/dezito/BattMind-Integration?style=flat-square)](LICENSE)
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-FFDD00?style=flat-square&logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/dezito)

[![Easy AI setup: paste one prompt into your AI chat](https://img.shields.io/badge/Easy%20AI%20setup-paste%20one%20prompt%20into%20your%20AI%20chat-7C4DFF?style=for-the-badge)](docs/ai-setup.md)

**Home battery optimisation that aims to save and earn as much money as possible from the battery.**

<p align="center">
  <a href="https://sloth.nu/battmind_video_retro_en.mp4" target="_blank"><img src="docs/images/dashboard-demo.gif" alt="The BattMind dashboard in use: battery level forecast, electricity prices, plan, settings and analysis" width="100%"></a>
</p>

- 💰 **Knows what every stored kWh cost** – grid or solar, charging and discharging loss and battery wear
- 📈 **Sells only when it pays** – after loss, wear and your own profit requirements (energy past its max. age is the exception)
- 🧠 **Plans 1–7 days ahead** – whole-period optimisation, or individually selectable rules that explain every decision
- 🔍 **Shows what the battery really earned** – savings, also against your inverter's own control (an estimate), forecast accuracy and a hindsight score per day
- 🔌 **Fits any controllable inverter** – the blueprint lets you map each action to your own inverter integration, so you set up the control yourself, with [ready-made actions](docs/README.md#inverters) for some
- 🧪 **What-if simulator** – replay the planner on your own history with another battery or other settings

<!-- ha-marketplace:exclude-start -->

[![Open BattMind in the Marketplace in your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=BattMind-Integration&category=integration)

<!-- ha-marketplace:exclude-end -->

**How it works:** prices, solar forecast and consumption → BattMind's plan → `sensor.battmind_powerwall_action` → the
included blueprint → your inverter. BattMind exposes what the battery should do; your automation applies it to the inverter.
The included blueprint does that once you have added your inverter's commands for each action.

<p align="center">
  <img src="docs/images/how-battmind-works.svg" alt="How BattMind plans the battery in ten steps: reads, prepares the data, learns, plans, dashboard, decides, publishes, blueprint, inverter, and the safety nets" width="100%">
</p>

> [!NOTE]
> This is the **integration version** of BattMind. It replaces the
> [PyScript version](https://github.com/dezito/BattMind) and can import its configuration and
> databases. See [Switching from the PyScript version](docs/migration.md).

🌐 <a href="https://dezito.github.io/BattMind-Integration/" target="_blank" rel="noopener"><strong>Documentation website</strong></a> – the documentation as a website with a menu.

📖 **[Documentation](docs/README.md)** – [tested integrations by country](docs/tested-integrations.md), [getting started](docs/getting-started.md), [how BattMind plans](docs/how-it-works.md),
every rule explained with examples, [inverter setups](docs/README.md#inverters), [how BattMind compares with other
optimisers](docs/comparison.md) and [FAQ](docs/faq-troubleshooting.md).

---

## Features

The full list is in [Features](docs/features.md).

- **Charging plan for 1–7 days** from electricity prices, forecasts and your own consumption history
- **Two ways to control the battery:** [whole period optimisation](docs/rules/optimizer.md) (default) or rules that decide each hour
- **[Charging rules](docs/rules/charging.md):** cheapest periods, fill up, most expensive periods, required before max level, negative prices, buy to sell, a periodic full charge and an optional battery level at a fixed time, with quiet hours and single hours you choose yourself
- **[Discharging rules](docs/rules/discharging.md):** profit only, prioritise by energy cost, before the sun and max. age of kWh
- **[Selling rules](docs/rules/selling.md):** maximise profit, sell excess kWh, minimum profit and excluded hours
- **[Storm warning](docs/rules/storm.md) (optional):** keeps the battery charged for a MeteoAlarm storm warning, or for strong wind gusts in the weather forecast
- **[Extra consumption for a period](docs/how-it-works.md#extra-consumption-for-a-period):** tell BattMind that the house will use e.g. 5 kW or 50 % more today or between two times; it charges for it only where that pays off, shows per hour what the plan does and what a plan for the normal consumption would have cost
- **[Solar](docs/rules/solar.md) (optional):** surplus charging, optimised solar charging, optional caution with the forecast, and a solar forecast from one of these, and/or own history:
  - [Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar): hourly, for the day sensors you enable; the
    only one drawn in the dashboard's price charts
  - [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/): built into Home Assistant; adds up the
    roof planes of a solar source in the Energy dashboard; the free plan covers today and tomorrow
  - [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast): learns your roof from your production
  - Own history: the weather forecast and your stored production per weather type, without a forecast integration and
    for the hours a forecast does not cover
  - So far only Solcast is [confirmed with real data](docs/tested-integrations.md)
- **[Cost price of the battery's energy](docs/how-it-works.md#the-cost-of-a-kwh-from-the-battery)** including source, loss and wear
- **[Main fuse](docs/main-fuse.md) (optional):** a live limit for charging from the grid from the phase sensors at the main meter, shared by several batteries and with Cable Juice Planner's cars (home battery or cars first). [Flexible loads](docs/flexible-load.md#under-the-main-fuse) can wait for room under it too
- **[Flexible load](docs/flexible-load.md) (optional):** a pool pump, a water heater or a washing machine runs its hours in the cheapest part of a daily window; BattMind turns a binary sensor on and your own automation switches the device. With a power in kW it also shows the planned cost and energy. A planning switch on the load's device pauses the planning when it is off, so your own automations can decide when BattMind plans
- **[Values for other consumers](docs/actions.md#values-for-other-consumers):** the cheapest and most expensive hours of the day, the price of power now and the solar surplus, for your own automations or the included blueprints for a relay by price (also SG Ready) and a consumer on the solar surplus
- **[Start an appliance now or wait](docs/actions.md#start-an-appliance-now-or-wait):** one sentence about a washing machine or a dishwasher you start yourself: when to start it, what that saves and where the power comes from
- **[Export stop at negative sell prices](docs/actions.md#export-stop-at-negative-sell-prices):** a binary sensor that is on while the real sell price is below a threshold, and a blueprint that runs your own actions to stop and restore the export. On by default
- **[Ask an AI assistant about the battery](docs/ai-tools.md) (optional):** an AI conversation agent in Home Assistant can read the battery's action, plan, cheapest start and savings, read only; a separate set can hold the battery or set extra consumption: each change is shown as a preview first, and the assistant is told to wait for your yes (Home Assistant cannot prove that you said it); nothing is sent unless you tick BattMind under the assistant
- **Price providers** (one or more):
  - **Current prices and forecast:**
    - [Energi Data Service](https://github.com/MTrab/energidataservice): tariffs and sell price; the forecast comes
      with *Carnot*
    - [Strømligning](https://github.com/MTrab/stromligning): tariffs and sell price; the forecast when its price
      forecasts are enabled
    - [Energy Price Forecast](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant): most of Europe
    - [Spot Forecast](https://github.com/cygnusb/ha-spot-forecast): wholesale prices with your VAT and surcharge
    - [Elprisprognos](https://github.com/AlexAsplund/ha-elprognos): wholesale prices with your VAT and surcharge
    - [Wattcast](https://github.com/SectorTll/wattcast-homeassistant): wholesale prices with your VAT and surcharge
  - **Current prices only** (your own published prices, next to a provider with a forecast):
    - [EPEX Spot](https://github.com/mampfes/ha_epex_spot)
    - [GE-Spot](https://github.com/enoch85/ge-spot)
    - [Octopus Energy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy)
    - [Nord Pool](https://github.com/custom-components/nordpool)
  - **With all of them:** the sell fee and the *Refund*, forecast prices corrected with their measured bias, and a [price database](docs/how-it-works.md#prices) as fail-safe.
    What each one needs for a sell price is under [Prices](docs/getting-started.md#prices)
- **[Expected electricity bill](docs/dashboard-analysis.md#expected-electricity-bill-this-month):** what the month is expected to cost, from the hours so far, the plan and your usual days
- **[One sensor for everything that needs attention](docs/faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention):** a failed plan, a lost sensor, missing prices or a repair, with the reason and since when
- **[Analysis](docs/dashboard-analysis.md#analysis)** and a **[what-if simulator](docs/what-if-simulator.md)**
- **[Ready-made dashboard](docs/dashboard-analysis.md)**, several instances, twelve languages (Danish, English, German, Polish, Ukrainian, Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian)
- **[Roadmap](docs/roadmap.md):** what may come, e.g. an electric car as a battery (V2H and V2G), and what has to be in place first

| Battery level costs and plan | Bill with and without battery | Charging history |
| --- | --- | --- |
| ![Battery level costs and the charge/discharge plan](docs/images/battery-level-costs-and-plan.png) | ![The bill of the period with and without the battery](docs/images/plan-total-with-and-without-battery.png) | ![Charging history](docs/images/charging-history.png) |

---

## How to control the home battery

BattMind sends **no commands** to your inverter. It exposes what the battery should do right now:

| `sensor.battmind_powerwall_action` | Meaning |
|---|---|
| `battery_stopped` | Stop charging and discharging because the configured battery temperature is unsafe or unavailable |
| `grid_charging` | Charge the battery from the grid now |
| `discharge_allowed` | Normal operation: the battery isn't really controlled – it charges from solar and discharges to the house as the inverter normally does |
| `force_discharge` | Discharge / sell to the grid now (the most expensive hours) |
| `force_solar_only_charging` | Charge from solar only, no discharging |
| `blocked_solar_charge` | Don't charge from solar (the surplus is sold instead) |

The easiest way is the **blueprint** that is installed with the integration
(*Settings → Automations & scenes → Blueprints → BattMind - control the home battery*). It works with all
inverters: you add what your inverter should do for each action, and optionally what should happen while
an EV is charging. If BattMind stops renewing its action, the blueprint's
[fail-safe](docs/actions.md#fail-safe) ends a forced mode, also when BattMind does not load after a restart. See [Actions and battery control](docs/actions.md) and the
[inverter pages](docs/README.md#inverters): [Huawei Solar](docs/inverters/huawei.md),
[SolarEdge](docs/inverters/solaredge.md), [Deye](docs/inverters/deye-solarman.md),
[Sofar](docs/inverters/sofar-solarman.md) and [Victron](docs/inverters/victron-gx.md) (the last four are checked
against the source, not tested).

Find a ready-made setup for your inverter, or share your own, under
[Blueprint setups](https://github.com/dezito/BattMind-Integration/discussions/categories/blueprint-setups).

The blueprint file is never overwritten on its own. If a new version arrives with a HACS update (or you
have edited the file yourself), a repair shows up after restart under *Settings → System → Repairs*. If
you choose to update, the file is replaced with the bundled version, and automations using it are
reloaded. If the file is deleted, the latest version is put back on the next restart.

`sensor.battmind_current_charging_rule` shows why (e.g. *Charging up to 💸*), and
`sensor.battmind_battery_level_needed` shows how much battery is needed until the next charge.
The main entities and services are listed in [Entities and services](docs/reference.md).

---

## Requirements

- Home Assistant **2026.11** or newer with recorder (default)
- A sensor for the home battery's **battery level** (%) and **power** (W)
- A sensor for the **house consumption** (W)
- Price integration: [Energi Data Service](https://github.com/MTrab/energidataservice), [Strømligning](https://github.com/MTrab/stromligning), [Energy Price Forecast](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant) and/or a spot forecast integration, EPEX Spot, GE-Spot, Octopus Energy or Nord Pool (HACS)
- Optional:
  - battery temperature sensor for a configurable charge/discharge safety stop
  - solar production (W)
  - a solar forecast: [Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar),
    [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/) or
    [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast)
  - a weather integration that supports `weather.get_forecasts` with cloud cover, e.g.
    [Meteorologisk institutt](https://www.home-assistant.io/integrations/met/),
    [AccuWeather](https://www.home-assistant.io/integrations/accuweather/) or
    [OpenWeather](https://www.home-assistant.io/integrations/openweathermap/)

---

## Installation

### HACS (recommended)

<!-- ha-marketplace:exclude-start -->

[![Open BattMind in the Marketplace in your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=BattMind-Integration&category=integration)

<!-- ha-marketplace:exclude-end -->

1. Open **HACS**, search for **BattMind**, install it, and restart Home Assistant.
2. Add the integration:

   [![Open your Home Assistant and add BattMind.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=battmind)

   or **Settings → Devices & services → Add integration → BattMind**.
3. Create the automation that controls the home battery, e.g. with the [blueprint](docs/actions.md#the-blueprint).

<!-- ha-marketplace:exclude-start -->

If **BattMind** does not show up in the HACS search, add it as a custom repository first: **HACS** → ⋮ →
**Custom repositories** → `https://github.com/dezito/BattMind-Integration` with type **Integration**, then search again.

### Manual

Download `battmind.zip` from the [latest release](https://github.com/dezito/BattMind-Integration/releases/latest),
unpack it into `config/custom_components/battmind` and restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

---

## Setup

Setup is done in the UI, split into small pages with help texts: prefix and language, the home battery
(sensors, size, levels, power, loss, wear, controllable modes and how it sits behind the main fuse), consumption,
price providers, solar panels and weather, advanced settings (days to plan, interval, dashboard, diagnostic file log)
and the database. The house's [main fuse](docs/main-fuse.md) is an entry of its own (**Add integration → BattMind →
Main fuse**), shared by every battery and by Cable Juice Planner. Each [flexible load](docs/flexible-load.md) is an
entry of its own too (**Flexible load**, once a home battery exists).
Everything can be changed afterwards under **Configure** on the integration, and it reloads when you save.
[Getting started](docs/getting-started.md) goes through every page and how to set the values.

---

## Dashboard

With **Dashboard in the sidebar** enabled (default), each instance gets its own dashboard,
e.g. `/battmind-dashboard`, with four views:

- **Overview:** battery level forecast, prices, status, charging history and the plan
- **Settings:** the planners and their limits, grouped, each with a "Read more"
- **Analysis:** what the battery earns and how well BattMind plans
- **What-if:** run the what-if simulator and view the last saved calculation

Every card is explained in [Dashboard and analysis](docs/dashboard-analysis.md). Once you save your own
changes to the dashboard, your version is kept. Press **Reset dashboard** (on the integration's device,
administrators only) to go back to the generated dashboard.

---

## Backup: export and import of data

A backup is one JSON file in `/config/battmind_backups/` with the databases, the settings (switches, numbers, ...) and the configuration from the setup. The folder is included in Home Assistant's own backups.

- **When you delete an instance**, a backup is saved automatically (`…_deleted.json`) before the databases are removed.
- **Export** (administrators) with the *Export data* button on the device, under **Configure → Backup** or with `battmind.export_data`.
- **Import into a new instance**: when you create a new one, the setup offers to restore one of the backups. The configuration is pre-filled, and databases and settings are restored on first start.
- **Import into an existing instance** under **Configure → Backup** or with `battmind.import_data` (`file: battmind_20261024_120000.json`). Databases and settings are replaced (the switch *Holiday mode* stays as it is), and the integration is reloaded. The current data is first saved as `…_before_import.json`, so an import can be undone. With `restore_configuration` the configuration is also taken over. Leave it off when the backup comes from another Home Assistant.
- **Backups from a newer version:** a backup in a format your BattMind can't read is not offered, and `import_data` refuses it without changing anything. Update BattMind first.
- **For a spreadsheet**: *Export history as CSV* saves the charging history and the daily economy as CSV files, and hours from such a file, or from another system, can be added to the history. See [History as CSV](docs/history-csv.md).

---

## Switching from the PyScript version

If `battmind_config.yaml` exists in the config folder, the setup offers to import its configuration and
databases, and the values of the old helpers are copied to the new entities. The PyScript files are only
read, never changed, so both versions can run side by side with different prefixes.
See [Switching from the PyScript version](docs/migration.md) for the steps and what became what.

---

## Troubleshooting

See [FAQ and troubleshooting](docs/faq-troubleshooting.md). In short:

- Turn on **Diagnostic file log** under **Configure → Advanced** (`battmind_<prefix>.log` in the config folder).
- Found a bug? As an administrator, press **Export debug info** on the device (or run `battmind.export_debug`) right after it happened, and follow the
  notification: it links to the file and to a prefilled GitHub issue. See [Report a problem](docs/faq-troubleshooting.md#report-a-problem).
- **Settings → Devices & services → BattMind → ⋮ → Download diagnostics** gives the same anonymised data without
  the databases.

---

## Removal

1. **Settings → Devices & services → BattMind**: delete each entry with **⋮ → Delete**. BattMind first saves the
   entry's data to `battmind_backups/<prefix>_<time>_deleted.json`, so it can be imported again in a new entry, and then
   removes its databases, its health-check data (`.storage/battmind.<entry id>.health`), its push notification state
   (`.storage/battmind.<entry id>.notices`), the last battery action (`.storage/battmind.<entry id>.action`), the hours
   you have chosen (`.storage/battmind.<entry id>.chosen_hours`), its repairs and its dashboard. Deleting a flexible
   load removes its run-time record (`.storage/battmind.<entry id>.flexible`).
2. Delete the automations that control the home battery, or switch them to other entities: they stop working without
   BattMind's entities.
3. **HACS** → BattMind → ⋮ → **Remove**, then restart Home Assistant.
4. Optional: delete what is left in the config folder: `battmind_backups/`, `battmind_debug/`,
   `battmind_history/`, `blueprints/automation/battmind/` and `battmind_<prefix>.log`.

---

## Support

BattMind is free and open source. If it saves you money or time, you can [buy me a coffee](https://buymeacoffee.com/dezito) to support further development. It is entirely optional: bug reports, feedback and stars on GitHub help just as much.

<a href="https://buymeacoffee.com/dezito" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

## License

GPL-3.0, see [LICENSE](LICENSE).
