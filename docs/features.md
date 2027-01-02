# Features

The full feature list. Back to the [README](https://github.com/dezito/BattMind-Integration/blob/main/README.md) · [Documentation index](README.md)

- **Charging plan for several days** (1–7 days) based on electricity prices, forecasts and consumption history
- **Two ways to control the battery** – [read more](rules/optimizer.md)
  - **Whole period optimisation** (default): calculates the cheapest action for every hour of the whole forecast
    period at once (charging loss, wear, solar, buy and sell prices and the profit requirements). Every action is
    shown as the rule it corresponds to, and the rule switches decide which actions it may use
  - **Rules:** the charge and discharge rules below decide each hour
- **[Charging rules](rules/charging.md) that can be switched on and off individually** – solar surplus always
  charges first, and grid charging never pushes out solar that would be sold for less than the grid kWh cost
  - **Cheapest periods:** charge in the cheapest periods for the day's consumption (number of periods and price limits are configurable)
  - **Fill up during cheapest period:** charge the battery fully in the cheapest period
  - **Most expensive periods:** charge for the most expensive hours the battery doesn't cover
  - **Required before max level:** only charge what is missing before the solar panels fill the battery
  - **Negative prices:** fill the battery when charging pays, even if the energy is never used
  - **Buy to sell:** charge cheaply from the grid only to sell the kWh again when it pays after loss and wear
  - **Full charge:** for LFP batteries that need a periodic full charge for battery-management-system calibration: when the battery has not reached its maximum level for the set number of days, charge it to the maximum level in the cheapest hours before the end of tomorrow (no switch, 0 days = off)
  - **Battery level target (off by default):** the battery is at the level you choose at the time you choose, every day, as cheaply as possible. It forces the plan and normally makes it more expensive; the plan overview shows by how much
  - **Quiet hours (off by default):** nothing is charged from the grid between two times you choose; the battery level target may use as few of them as it needs, or none if you say so
  - **Choose an hour:** say *charge* or *do not charge from the grid* for single hours of the plan, on the dashboard or with the action `battmind.choose_hours`; the rest of the plan is worked out around it
- **[Discharging rules](rules/discharging.md)**
  - **Profit only:** block discharging in hours where the battery's kWh cost (incl. loss and wear) is higher than the price
  - **Prioritise by energy cost:** save the battery for the most expensive hours until it is charged again
  - **Before the sun:** use/sell the battery before the sun fills it anyway and the surplus would be sold cheaply
  - **Max. age of kWh:** energy older than X hours is used even without profit, and sold when that pays more
- **[Selling rules](rules/selling.md)**
  - **Maximise profit:** sell in the most expensive periods when that pays more than using the energy yourself
  - **Sell excess kWh:** sell the energy that isn't used before the battery is empty or full again (forced discharge)
  - **Use midnight battery level:** only look until midnight instead of the whole forecast period
  - min. profit per kWh and in total, min. kWh per sale, reserve for the house (optionally larger when the consumption forecast is often off, off by default), and exclude specific selling hours
- **Charging power by battery level** – BattMind measures how much slower the battery charges when it is nearly full and the plan only counts on the energy it takes ([read more](dashboard-analysis.md#charging-power-by-battery-level))
- **Discharging power at a low battery level** – BattMind measures how much slower the battery discharges when it is nearly empty and the plan only counts on the energy it gives ([read more](dashboard-analysis.md#discharging-power-at-a-low-battery-level))
- **[Storm warning](rules/storm.md) (optional)**
  - Choose MeteoAlarm's binary sensor under *Configure → Solar panels, weather and storm warning* (off by default): for a wind, snow/ice or thunderstorm warning with a start time at or above the chosen level, the battery is kept at the level the house needs during the warning with no solar plus a buffer for a forecast that is off (at least 20 %), and nothing is sold under it
  - Or choose a weather entity: [strong wind gusts in its hourly forecast](rules/storm.md#wind-gusts-in-the-forecast) (from 25 m/s, or your own limit) count as a storm too. One of the two is enough, and the dashboard says which one it is
- **[Extra consumption for a period](how-it-works.md#extra-consumption-for-a-period)** – the house will use e.g. 5 kW or 50 % more today or between two times: the plan adds it to the forecast, charges for it only where that pays off, and shows per hour the normal and the new forecast and what the plan does, with the price difference to a plan for the normal consumption; the hours are kept out of the consumption history afterwards
- **[Solar](rules/solar.md) (optional)**
  - **Solar surplus charging:** include the solar surplus in the plan
  - **Optimise solar charging:** sell the solar surplus in the expensive hours and fill the battery in the cheap solar hours instead
  - **Correct the solar forecast with measured production:** the plan multiplies the forecast integration's forecast by what the sun gave over the last 14 days, or over the last 4 days when they gave clearly less (under 90 % of it), leaving out hours with a lost solar sensor (a switch, on by default; [how it works](how-it-works.md#solar-forecast))
  - **Be cautious with the solar forecast:** the plan counts on less sun the further ahead it is, from Solcast's own low estimate or a fixed deduction (a switch, off by default, because it can cost money when the sun comes anyway; [how it works](how-it-works.md#be-cautious-with-the-solar-forecast))
  - **For a system that limits its export:** an option in the setup leaves out the hours in which the sun may have been cut
  - **Solar forecast** from one of these, and/or own history:
    - [Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar): hourly, for the day sensors you enable; the
      only one drawn in the dashboard's price charts
    - [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/): built into Home Assistant; adds up the
      roof planes of a solar source in the Energy dashboard; the free plan covers today and tomorrow
    - [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast): learns your roof from your production
    - Own history: the weather forecast and your stored production per weather type, without a forecast integration and
      for the hours a forecast does not cover
    - So far only Solcast is [confirmed with real data](tested-integrations.md)
- **Consumption forecast** from own history: average, EMA or trend
- **[Values for other consumers](actions.md#values-for-other-consumers):** the cheapest and most expensive hours of the day, the price of the power the house uses now and the solar surplus for a heat pump, a water heater or another consumer of your own automations, with blueprints that switch a relay by price (also SG Ready) and a consumer on the solar surplus
- **[Start an appliance now or wait](actions.md#start-an-appliance-now-or-wait):** one sentence on the dashboard about a washing machine or a dishwasher you start yourself: when to start it, what that saves and whether the sun, the battery or the grid covers it. The energy in the battery is never counted as free. Off until you give the energy of a run
- **[Export stop at negative sell prices](actions.md#export-stop-at-negative-sell-prices):** a binary sensor that is on while the real sell price of the period is below a threshold you set, and a blueprint that runs your own actions to stop and restore the export. On by default; BattMind never controls the inverter, and the plan does not count on the stop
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
  - **With all of them:** the sell fee and the *Refund*, and forecast prices corrected with their measured bias.
    What each one needs for a sell price is under [Prices](getting-started.md#prices)
- **[Cost price of the battery's energy](how-it-works.md#the-cost-of-a-kwh-from-the-battery):** what the energy in the battery has cost (grid, solar, charge/discharge loss and wear)
- **Detailed charging history and overview** as markdown
- **[Analysis](dashboard-analysis.md#analysis)** of what the battery earns and how well BattMind plans
- **[AI assistant tools](ai-tools.md)** (optional) – tools for an AI assistant in Home Assistant: read-only status, plan, cheapest start and savings, and a separate set that can hold the battery or set extra consumption: each change is shown as a preview first, and the assistant is told to wait for your yes; nothing is sent unless you tick BattMind under the assistant
- **[What-if simulator](what-if-simulator.md):** replay the BattMind planner (rules or optimisation) on your history and compare battery capacity, power, loss, wear, reserve, the controller and every planning setting without changing the active plan; it skips incomplete hours, uses available Recorder/statistics history, restarts each data segment at the battery's minimum level, and applies historical sell tariffs conservatively
  - economy per month: charged (grid/solar), discharged, charge price, value of a discharged kWh, margin per kWh and savings
  - charged and discharged per rule, cycles and wear
  - what BattMind [saved against plain self-use](dashboard-analysis.md#savings-against-plain-self-use), the inverter's own control, per
    day and month (an estimate)
  - measured round trip loss against the configured loss, and self-sufficiency (solar, battery, grid)
  - the battery system's [measured standby use](dashboard-analysis.md#measured-standby-use), which the plan can
    optionally count on
  - the house's [base load](dashboard-analysis.md#base-load) at night and what it costs per day, month and year (an estimate)
  - the error of each consumption forecast type against the actual consumption, and why another type is suggested when it is more accurate; optionally the most accurate type is chosen automatically
  - the price forecast against the real prices per day ahead: the error, and how often it found the cheapest and most expensive hours
  - a hindsight score per day, planned against what happened, days with an empty battery in the most expensive
    hours, and planned against measured solar surplus
  - the first time, the last year is read from Home Assistant's long-term statistics
- **[Ready-made dashboard](dashboard-analysis.md)** in the sidebar with overview, settings, analysis and a what-if comparison, built from your setup
- **Fail-safe:** BattMind stores the prices in its own [price database](how-it-works.md#prices). Hours
  without a price are filled from it, and if the price integration is down, the last prices are kept for 2
  hours, and then planning falls back to the database
- **Fail-safe for the battery action:** when BattMind stops renewing its action, the included blueprint ends a
  forced mode with normal operation, and runs normal operation when BattMind is not loaded after a start. Only in
  that last case can a temperature stop be lifted ([read more](actions.md#fail-safe))
- **[Expected electricity bill](dashboard-analysis.md#expected-electricity-bill-this-month):** what the month is expected to cost, from the hours so far, the plan and your usual days, with a range
- **[One sensor for everything that needs attention](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention):** a binary sensor, and a card on the dashboard, that say what is wrong and since when
- **Multiple instances:** each instance has its own prefix (e.g. one per battery)
- **Languages:** Danish, English, German, Polish, Ukrainian, Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian
- **Does not run in Home Assistant's main thread:** all calculations run in BattMind's own worker threads (the what-if
  simulator has a thread of its own), so Home Assistant is not blocked while the plan is calculated

| Battery level costs and plan | Bill with and without battery | Charging history |
| --- | --- | --- |
| ![Battery level costs and the charge/discharge plan](images/battery-level-costs-and-plan.png) | ![The bill of the period with and without the battery](images/plan-total-with-and-without-battery.png) | ![Charging history](images/charging-history.png) |

| Economy per month | Planned against actual |
| --- | --- |
| ![Economy per month analysis](images/economy-per-month.png) | ![Planned against actual analysis](images/planned-against-actual.png) |
