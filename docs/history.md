# The story behind BattMind

BattMind plans a home battery in Home Assistant: when to charge it from the grid or the sun, when the house uses it, and when to sell from it. It has lived in two generations: a PyScript in Home Assistant (from April 2025) and, since October 2026, a native Home Assistant integration installed through HACS. Its code was cloned from [Cable Juice Planner](https://github.com/dezito/Cable-Juice-Planner-Integration) (CJP), the EV charging planner, and changed to plan a home battery.

The goal has never changed. When I got a home battery, I wanted it to earn or save as much money as possible, without having to think about it or plan it.

```mermaid
%%{init: {'gitGraph': {'mainBranchName': 'PyScript', 'showCommitLabel': true}}}%%
gitGraph
  commit id: "2025-04 cloned from CJP"
  commit id: "2026-03-10 on GitHub" tag: "v0.1"
  commit id: "2026-06-04 selling" tag: "v0.5"
  commit id: "2026-07-03 most profit" tag: "v0.6"
  commit id: "2026-09-23 Stromligning" tag: "v1.0"
  commit id: "2026-10-07" tag: "v1.0.5.1"
  branch Integration
  commit id: "2026-10-23 HACS" tag: "v1.0.0"
  commit id: "2026-10-30 What-if" tag: "v1.0.4"
  commit id: "2026-11-19 setup suggestions" tag: "v1.1.0"
  commit id: "2026-11-27 storm warning" tag: "v1.2.0"
  commit id: "2026-12-06 prices abroad" tag: "v1.3.0"
  commit id: "2026-12-09 CJP 2.0" tag: "v1.3.4"
  commit id: "2026-12-13 main fuse" tag: "v1.4.0"
  commit id: "2026-12-20 flexible load" tag: "v1.4.3"
  commit id: "2026-12-20 solar savings" tag: "v1.4.4"
```

| | PyScript | Integration |
| --- | --- | --- |
| Period | April 2025 to October 2026 | October 2026 onwards |
| Runs as | `pyscript/battmind.py` in Home Assistant, next to CJP | `custom_components/battmind` |
| Install and update | Shell scripts, and CJP had to be installed | HACS |
| Configuration | `battmind_config.yaml` and `input_*` helpers | Config flow in the UI |
| Commits | 206 (on GitHub from March 2026) | 525 (by v1.4.4, 20 December 2026) |
| Size | `battmind.py` grew from 7,448 to 9,080 lines, plus CJP's modules | About 39,000 lines of Python and 113 test files |

## Chapter 1: PyScript (April 2025 – October 2026)

The coding started in April 2025, on the same principle as CJP: my older brother should be able to use it for his home battery too. On 10 March 2026 it was put on GitHub, so others could use it as well.

The PyScript version lives in [BattMind-PyScript](https://github.com/dezito/BattMind-PyScript), originally named BattMind. Its first commit there, on 10 March 2026, was released as v0.1 the same day.

The code was cloned from CJP and changed to plan a home battery and the house's consumption instead of a car and its driving distance. The first commit on GitHub still had CJP's README. `battmind.py` was 7,448 lines by then, with translations in six languages and the same update, uninstall and hardlink scripts as CJP.

BattMind had no helper modules of its own. It used the modules of the CJP PyScript, so CJP had to be installed, and several releases required a minimum CJP version first (v1.4 for BattMind v0.7, v1.5 for v1.0.3 and v1.5.1 for v1.0.5).

On GitHub it had 206 commits and 37 releases in seven months, up to v1.0.5.1 on 7 October 2026.

### Learning the battery (March – May 2026)

- The charging and discharging loss was measured from the history, once enough charge cycles had been seen.
- Charging in the periods required before the battery reaches its maximum level, filling up in the cheapest hour, and a battery level target at midnight.
- A battery level sensor, and a better prediction of the battery level and the energy flow through the day.

### Selling and profit (June – August 2026)

- Forced discharge: the battery could sell to the grid.
- Warnings for a low battery level and for excess energy.
- The cost of the battery loss counted in the price of every kWh in the battery.
- A charging history with an energy summary.
- Discharging power limits, a minimum profit per kWh, a minimum amount of excess energy before selling, and *most profit*: discharge in the hours that pay the most, not just whenever it pays.
- A choice of forecast type, price forecasts beyond the published prices, and a correction factor in the charging plan.

### Version 1.0 (September – October 2026)

- Offline price handling, separate sell prices and sell tariffs.
- v1.0 on 23 September 2026 added Strømligning, a separate sell entity for Energi Data Service and a sell fee.
- The last releases (30 September – 7 October) brought prices in intervals shorter than an hour, diagnostic file logging, a maximum age for the energy in the battery before it is discharged, a minimum total profit, and a Home Assistant dashboard.

By the last release, `battmind.py` had grown to 9,080 lines.

### Why it had to change

BattMind shared CJP's limits: one large file, `input_*` helpers, YAML files and shell scripts. It also depended on another PyScript being installed in the right version. Like CJP, it had to become an integration.

## Chapter 2: A native integration (October 2026 onwards)

[BattMind-Integration](https://github.com/dezito/BattMind-Integration) was released as v1.0.0 on 23 October 2026, the same day as the CJP integration. In its first two months it had 525 commits and 29 versions, not counting the betas, up to v1.4.4 on 20 December 2026. November 2026 alone had 224 commits.

The rewrite changed the foundation, the same way as for CJP:

- **HACS and the UI.** BattMind is installed through HACS and [set up in a config flow](getting-started.md), instead of YAML files, `input_*` helpers and shell scripts. It no longer needs CJP, but works with it when both are installed.
- **No direct commands to the inverter.** BattMind publishes what the battery should do now, and [a blueprint](actions.md) turns it into commands for your inverter.
- **A real code structure.** The single file became packages: `engine` (planner, optimiser, pricing, energy, history, analysis, what-if), `coordinator`, `prices`, `flow` (setup) and `management`.
- **Its own worker thread.** The plan is calculated in its own thread without blocking Home Assistant.
- **[Migration from PyScript](migration.md).** The setup reads the old configuration and database files but never changes them.
- **Tests and CI.** 113 test files, Ruff checks, and test runs against the latest Home Assistant release.
- **[A ready-made dashboard](dashboard-analysis.md)** in the sidebar, in Danish, English, German, Polish, Ukrainian, Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian.

### Built together with Claude

Like CJP, the integration was built together with Claude, Anthropic's AI assistant. Claude helped write the code; it is not part of what runs in Home Assistant, and BattMind itself does not use a language model. Its optional [AI tools](ai-tools.md) let an AI assistant you choose read its results; a second, optional set can hold the battery or set extra consumption, and every such change is a preview first, with a code from that preview and an assistant that is told to wait for your yes.

### Next version

- A [battery level target](rules/charging.md#-battery-level-target): the battery is at a level you choose at a time you choose, every day, as cheaply as possible. It is off by default, because it forces the plan and normally makes it more expensive; the plan overview shows by how much.
- [Quiet hours](rules/charging.md#-quiet-hours) without charging from the grid, and [single hours you choose yourself](rules/charging.md#-choose-an-hour): charge, or do not charge from the grid. The plan is worked out around them. Both change nothing until you use them.
- A [holiday mode](how-it-works.md#holiday-mode): turn it on while the house is empty, and those hours are left out of the learned consumption for good. A repair tells when the use looks like somebody is home again.
- The analysis shows what BattMind [saved against plain self-use](dashboard-analysis.md#savings-against-plain-self-use), the inverter's own control: an estimate per day and month, with the days that could not be compared counted beside it. Days where BattMind did worse are shown as they are.
- The plan says [why the battery is not charged from the grid](faq-troubleshooting.md#the-reason-in-the-plan) on a day, with the figures it used, and the overview shows [what a kWh in the battery is worth now](how-it-works.md#what-a-kwh-in-the-battery-is-worth-now) beside what it has cost.
- Another integration can keep the battery from discharging for a few minutes with the action `battmind.hold_battery`, for example for a heater on cheap grid power; see [hold the battery](actions.md#hold-the-battery-for-another-consumer).
- Optional read-only [AI assistant tools](ai-tools.md) (`battmind_status`, `battmind_plan`, `battmind_cheapest_start`, `battmind_savings`) let an AI conversation agent answer questions about the battery. BattMind registers them with Home Assistant when a battery entry is set up; nothing is sent anywhere unless the assistant is allowed to use BattMind.
- A second, separate set of [AI assistant tools](ai-tools.md#changing-the-battery-separate-api) (**BattMind (may make changes)**) can hold the battery for 5 to 180 minutes, release that hold, and set or clear extra consumption. Every change is a preview first and needs a single-use code from that preview; it is read back before it is reported as changed, limited to 10 applied changes per hour per battery, and logged in memory.
- A [flexible load](flexible-load.md#under-the-main-fuse) can wait for room under the main fuse: *Run now* turns on only when its phases have room, and the load is paused when the fuse is overloaded and the batteries and the cars do not give way enough. It is off by default and needs the load's power and phases, and your automation must also turn the device off when *Run now* goes off. The time a load is kept off is planned later in its window.
- The history can be saved as [CSV files for a spreadsheet](history-csv.md), and hours from an earlier export or from another system can be added to it. An import only adds days without a history, and it does not change the plan or the price of the energy in the battery.
- The [storm warning](rules/storm.md#wind-gusts-in-the-forecast) can also follow the wind gusts in a weather forecast, alone or together with MeteoAlarm. It is off until you choose a weather entity.
- The plan can be [cautious with the solar forecast](how-it-works.md#be-cautious-with-the-solar-forecast): it counts on less sun the further ahead it is. It is off by default, because it can cost money when the sun comes anyway.
- [Start an appliance now or wait](actions.md#start-an-appliance-now-or-wait): one sentence about a washing machine or a dishwasher you start yourself, with the sun and the home battery counted at what they are really worth. The cheapest start time action and the AI tool give the same cost when they get the energy of the run.
- BattMind finds out when the battery power [turns its sign round](faq-troubleshooting.md#repairs) after the setup, and leaves hours with a [house consumption sensor that stands still](how-it-works.md#a-consumption-sensor-that-stands-still) out of what it learns.
- A [fast alarm](actions.md#the-alarm-for-the-action-going-on) when the battery stands still or goes the other way in a grid charge or a sale, about 20 minutes after it began, with a repair and, if you have chosen it, a push message. It only informs.
- The analysis shows the house's [base load](dashboard-analysis.md#base-load), what it uses all the time at night, and what that costs per day, month and year (an estimate).
- [One sensor](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention) says when something needs your attention, with the reason and since when. The dashboard shows the same list.
- The dashboard shows what the electricity is [expected to cost this month](dashboard-analysis.md#expected-electricity-bill-this-month), with a range and what it is made of.
- Seven more languages: Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian, next to Danish, English, German, Polish and Ukrainian.
- The what-if simulator shows the bill [with and without solar panels and battery](what-if-simulator.md#with-and-without-solar-and-battery), and what [more solar panels](what-if-simulator.md#more-solar-panels-in-steps) would have saved.
- New prices are [used soon after they are published](how-it-works.md#the-loop): BattMind checks the prices when a price sensor changes, not only once an hour, and makes a new plan when they are different.

### v1.0.0 – v1.0.9 (23 October – 10 November 2026)

- A [whole period optimisation](rules/optimizer.md) looks at the whole plan at once (7 days by default) and picks the battery action for every hour, so the bill of the period is as low as possible. If it cannot settle, the rules take over.
- Price forecast correction, and a debug export for troubleshooting.
- The [what-if simulator](what-if-simulator.md) replays your own history with another battery, other rules or other settings.
- Battery efficiency curves for charging and discharging, and loss measurement with outlier detection.
- The charging plans of CJP's cars are taken into account.
- A learning phase: no risky decisions until BattMind knows your consumption, and the consumption history is filled from Home Assistant's long-term statistics, so a new installation plans with real data right away.
- Controllable modes, for inverters that cannot run every battery mode.
- The profit requirements and the maximum age now follow the energy out of the battery, kWh by kWh.
- A corrupt database file is restored from an automatic daily copy.

### v1.1.0 (19 November 2026)

- Setup suggestions from your history: BattMind reads the recorder and suggests the battery power sign and whether the house consumption includes the battery.
- CJP's chargers are left out of the house consumption automatically.
- The what-if simulator got its own tab on the dashboard.

### v1.2.0 (27 November 2026)

- A check that the battery follows the plan, and a *Test my automation* button that tries each action right away.
- A [storm warning](rules/storm.md) that keeps the battery charged for a MeteoAlarm warning, and a periodic full charge for LFP batteries.
- Push notifications for problems, storms, finished learning and a daily plan summary.
- Forecast.Solar and Helios Forecast next to Solcast, and inverter guides.

### v1.3.0 – v1.3.4 (6 – 9 December 2026)

- Prices outside Denmark: Energy Price Forecast, Spot Forecast, Elprisprognos, Wattcast, EPEX Spot, GE-Spot, Octopus Energy and Nord Pool next to Energi Data Service and Strømligning (see [Tested integrations](tested-integrations.md)).
- A fail-safe for forced modes: if BattMind stops calculating, a forced charge or discharge does not run on.
- The solar forecast corrected with the measured production, and a larger reserve for the house when the consumption forecast is often off.
- Values for your other consumers (the cheapest and most expensive hours, the price of the power the house uses now, the solar surplus), with two new blueprints: a relay switched by price (also SG Ready) and a consumer switched on the solar surplus.
- A consumption forecast per weekday, and charges and sales that follow 15-minute price periods.
- v1.3.4 works with Cable Juice Planner 2.0.

### v1.3.5 – v1.4.4 (11 – 20 December 2026)

- [Extra consumption for a period](how-it-works.md#extra-consumption-for-a-period): tell BattMind that the house will use more than usual, and see what the plan does about it and what it costs.
- [Main fuse](main-fuse.md): a live limit for charging from the grid, shared by several batteries and with CJP's cars, with a choice of whether the home battery or the cars come first. It also has a limit for the cars while the grid is gone.
- [Flexible load](flexible-load.md): a pool pump, a water heater or a washing machine runs its hours in the cheapest part of a daily window. With it, BattMind plans more than the battery.
- [Export stop at negative sell prices](actions.md#export-stop-at-negative-sell-prices): a sensor that says when selling costs money, and a blueprint that runs your own actions to stop the export.
- [Set up with an AI assistant](ai-setup.md): a prompt to paste into an AI chat of your own, which then guides you through the setup.
- One live notification on the phone while the battery charges from the grid or sells.
- A guide for [Victron (GX with ESS)](inverters/victron-gx.md), checked against the source but not tested.
- The dashboard's cards can be used [on your own dashboard](dashboard-analysis.md#using-the-cards-on-your-own-dashboard), and the analysis shows [what the solar panels and the battery save](dashboard-analysis.md#solar-panels-and-battery-together), each and together.
- A [roadmap](roadmap.md) for what may come, such as an electric car as a battery.

## BattMind and CJP today

BattMind and CJP are still siblings. They were released as integrations on the same day, share parts of their code, and [work together](cookbook.md#together-with-cable-juice-planner-ev): BattMind leaves CJP's chargers out of the house consumption and takes the charging plans of its cars into account. Since December 2026 they can also share the house's [main fuse](main-fuse.md#together-with-cable-juice-planner).
