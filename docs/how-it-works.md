# How BattMind plans

This page explains the model behind the decisions. Read it when the battery does something you didn't expect.

## The loop

Every few minutes (the **interval**, default 5 min) BattMind:

1. reads the battery level, the prices, the consumption history, the solar forecast and the settings
2. recalculates the plan – but only when one of these has changed since the last time
3. sets `sensor.<prefix>_powerwall_action` to what the battery should do **right now**

**Prices** are read at the start, at minute 2 of every hour, and when a price sensor of your provider changes (for example when
tomorrow's prices are published around 13:00). A change is checked about 30 seconds after the first one of a burst. The check waits for a
running job (a plan or a read) and then takes one snapshot of the price sensors and works the prices out on a copy of the provider.
Nothing is stored unless the hours from the current hour on, or their prices, really changed and the check loses no hour that the stored
or the planned prices have: partial data is kept out. When the stored prices differ from the ones of the last plan, a plan follows.
At most one check runs every 5 minutes, counted from the end of the previous check, and that includes a check that found nothing: prices
that arrive within 5 minutes after a harmless check are checked when the 5 minutes are over, so they can wait up to 5 minutes. A tick of
the current hour alone does nothing, and an unrelated attribute gives no plan. While a price sensor that gave prices at the last stored
read is unavailable or a selected tariff has no number, nothing is checked; the scheduled reads work as before (an Energi Data Service read without its tariffs is checked, see Prices). A price sensor that gave no prices at the last read (a dead backup, say) does
not stop the others.
Missing or unavailable prices never trigger a plan, and the price change check does not read a price sensor that is unavailable (the scheduled read is unchanged). Every provider takes its
prices from Home Assistant sensors, so every provider benefits; BattMind makes no request of its own.

The plan covers **days to plan** (default 7: today and the next six days). It is shown on the dashboard
with a reason for every hour: first the key figures of the period (the gain, what the battery is charged from the grid and from solar,
and what it sells) with the full bill one click away, then a section for each day with something planned,
with the hours of the day as coloured squares (see [Emojis](emojis.md)), the kWh charged from the grid and sold from the battery that
day, and a row for each stretch of hours with its reason and the battery level at its end. Today and
tomorrow are shown; the later days are behind *Show all days*.

Because the plan is recalculated from the new battery level every interval, a charge hour stops once its
planned kWh are in the battery, and a charge planned for half an hour really is half an hour.

<p align="center">
  <img src="images/how-battmind-works.svg" alt="How BattMind plans the battery in ten steps: reads, prepares the data, learns, plans, dashboard, decides, publishes, blueprint, inverter, and the safety nets" width="100%">
</p>

BattMind never controls the inverter itself: the included blueprint, or your own automation, does what the
[action](actions.md) says. How the plan is made is under [Rules and optimisation](#rules-and-optimisation), and the
order in which the action for right now is chosen under [From plan to action](#from-plan-to-action).

## What goes into the plan

### Consumption forecast

BattMind stores the house's consumption for every hour of the day (without battery charging and ignored
consumers, default the last 56 days, 8 weeks). Use often differs from day to day (a weekend, a weekly day
off, a washing day), so the forecast for an hour is made from the same weekday's values of that hour once
there are at least 4 of them, and from every day's values until then. The forecast is made from those values
with the **forecast type** you select:

| Type | Good for |
|---|---|
| **EMA** (default) | most houses: recent days count more, but one odd day doesn't take over |
| **Trend** | consumption that steadily rises or falls (e.g. into winter); never below 0 W, also when a falling trend over a few weekdays points there |
| **Average** | a very regular consumption |

The forecast is then corrected by how the last 48 hours went: if the house used 10 % more than forecast,
the forecast is raised 10 % (each hour is compared with the forecast of its own weekday). Hours of the day without history, and hours whose forecast is 0 W, are left
out of the correction. The correction is the energy the house used over the energy forecast for the same hours, so one hour with
a very small forecast and a normal use moves it very little. It always stays between 0.5 and 3.0: a house that stands empty or fills up again changes
the forecast of the whole plan by at most that much, until the history has caught up. The [analysis](dashboard-analysis.md#forecast-accuracy) shows which type
would have been most accurate for your house; with the switch *Choose the forecast type automatically* on,
the plan uses that type by itself (after 7 days of measurements, switching only when another type has at
least 5 % less error).

At every start BattMind fills the days missing in the consumption history from Home Assistant's long-term
statistics (as many days as the consumption history keeps). A new installation therefore plans with the
house's real consumption right away, and hours where Home Assistant wasn't running are filled in later.
Days already in the history are kept. This needs statistics (`state_class: measurement`) for the house
consumption, the ignored consumers and the battery power; an hour where one of them is missing is left out.
The Cable Juice Planner chargers that BattMind adds by itself count as ignored consumers too, but one without
any statistics is simply left out, so it doesn't stop the whole backfill.
The battery power is the average of the hour, so an hour that both charged and discharged only counts the
difference.

### A consumption sensor that stands still

When the house consumption sensor shows exactly the same number for 6 hours or more, it is usually stuck, and its hours say
nothing about the use of the house. At the end of the hour BattMind finds them, also the first ones, and leaves them out of the
learned consumption and solar surplus, the 48 hour correction and the judgement of how well the forecast hits. A partly covered hour
counts as a whole one.

- The consumption rows are only left out while at least 3 other days of that hour are left, and only when those are the majority. A coarse
  sensor that really is steady most nights therefore keeps its nights, and BattMind does not go back to learning.
- The learned solar surplus leaves them out in the same way, as long as the others are the majority.
- A sensor of the grid and the sun shows 0 while the battery covers the house. Those hours are not left out: BattMind measures the use
  of the house at the battery then.
- Costs, savings, the expected bill and the charging history keep the hours as they were measured.
- A [repair](faq-troubleshooting.md#repairs) tells you about the sensor.

### Holiday mode

**Settings → Holiday mode** (switch `switch.<prefix>_holiday_mode`, off by default) tells BattMind that the house is empty,
e.g. on holiday. Turn it on when you leave and off when you are back.

- While it is on, the hours it covers (a partly covered hour counts as a whole one) are **not normal use**: they are left
  out of the learned consumption for good: the hourly consumption and solar surplus history, the long-term statistics
  backfill, the forecast rows the plan reads (the same weekday's or every day's), the learning days and the forecast
  backtest. The forecast of normal days is therefore not lowered by the holiday.
- The 48 hour correction of the forecast follows the low use **while the switch is on**, so the forecast of the holiday comes
  down. The correction is limited (0.5 to 3.0 times the forecast), so a house that is empty may still get a forecast that is
  higher than what it uses. When the switch is **off**, the holiday hours count as neutral in the correction (measured = forecast), so the first days
  at home start from the normal learned use.
- The periods are stored (start and end, naive local time; the open one ends when the switch is turned off) and kept
  across restarts, reloads and backups. A period is forgotten once the consumption history no longer keeps its days (at most 100 days: the highest setting, so a lower setting does not forget one early).
- A restore of an older backup keeps the periods of the current database too. A holiday that was running when the backup was
  made ends in the restored data at that time (or when the current database says it ended), so the days since then stay
  normal days. The switch itself is not part of a backup: it stays as it is now, whatever an older backup says.
- Costs, savings, the charging history and the analysis of the hours still count the holiday days. A holiday hour is not
  used to judge how well the forecast hits.
- If too few normal days are left in the consumption history, BattMind shows its usual learning state, the same as on a new
  installation. An hour of the day that has no normal day at all is known to the forecast as no history (its existing rule, which
  reads it as 0 kWh); the learning state is shown for it, and the learning rules stay off.
- The switch changes the period at the time you change it; an off switch while Home Assistant was stopped is noticed at
  the next start, so the period then ends at that start.

- **A forgotten switch:** while the switch is on, BattMind stores the measured use and the normal forecast of every whole
  hour, and judges from those hours whether somebody is home again. If it looks like it, it raises the repair **You seem to be
  home again**, usually one to one and a half days after you came back, and after about three days when the use is less clear.
  BattMind **never turns the switch off by itself**: it only tells.
  - Each hour counts up to its own forecast at most, so a car charge or a sauna is one normal hour, not many. A day is 24
    hours with at least 22 judged ones. A use of 0 W (the battery's charging and ignored consumers are taken off it) is a
    measurement; an hour with a forecast of 0 has no weight.
  - The level of the holiday is the use of its **lowest day** as a part of the forecast. It can only go down, so the days at
    home after a forgotten switch do not raise it.
  - When that level is at most 50 % of the forecast, the repair is raised when the last 24 hours have come at least 60 % of
    the way from the level to the normal forecast, at least 6 of those hours are clearly above the holiday's own use around that
    time of day, and the rise has lasted at least 20 hours. Unless it went on without a break, at least 4 of its hours must also
    lie outside its longest unbroken stretch, so one evening is not enough.
  - The holiday's own use of an hour is the highest use of the low days in that hour or the one before or after it, so a heater
    that runs at changing hours in the empty house does not count as people. An hour is learned a day later, when the days on
    both sides of it were low.
  - The repair is also raised after three days in a row with at least 70 % of the normal forecast each, for example in a house that
    uses nearly half when it is empty, or when guests use far more than normal. When the use has never been clearly low, it has
    another text, **The holiday mode is on, but the use looks normal**.
  - The time in the repair is the first hour of the rise. It is found once, and it and the figures do not change while the repair
    is there. It can be some hours late when you came back at night, or at an hour when an appliance also ran in the empty house.
  - The repair clears when the switch is turned off, when the use of 24 hours is back at the lowest level or close to it, or
    after two days in a row that are both at most 50 % of the forecast and less than halfway from the lowest day to the 60 % above
    (a cold spell that eases). If you come back after that, the repair gets a new time.
  - An hour is not judged when it has no measurement or no learned forecast, when the consumption or the battery power sensor
    was lost, when it has extra consumption, or while BattMind is learning. Such hours never raise the repair and never clear it.
  - It can be wrong: heating that lifts the use of an empty house most of the way to normal for about a day looks like people,
    a long visit can too when an appliance of the empty house runs for hours at a new time around it, and a house where somebody
    only comes by in the evenings is not found. An empty house that uses between 50 % and 70 % of the
    forecast is not judged as either.
  - The attribute `holiday_check` of the action sensor shows the judgment, see [the attributes](actions.md).
- **Storm warning buffer:** when the last 30 days hold too few measured days because of a holiday, the buffer comes from the
  last 30 measured days before it, also after two holidays close together, not from the default of 20 %.

### Extra consumption for a period

When you know the house will use more than usual (a sauna, guests, a heat pump on high), set it under
**Settings → Extra consumption**, like a trip in Cable Juice Planner. One period at a time:

- **Extra consumption (kW)**: a constant extra power, e.g. 5 kW is 5 kWh more in each full hour of the period.
- **Extra consumption (%)**: or a share more than the forecast, e.g. 50 %. Setting one sets the other to 0.
- **Extra consumption from / until**: the period. A value set without a start starts now and ends at midnight
  (today); a start without an end ends at the following midnight; an end without a start starts now; an end before
  the start moves the start to an hour before it (not before now), and an end in the past clears the period. A
  period is planned from now on: a start set in the past starts now, so nothing that is already measured is changed. The period is cleared by itself once its end has passed, or with
  **Reset extra consumption**. An amount restored without a start or an end after a restart gets them the same way.

The plan adds the extra to the consumption forecast of every hour the period covers, in proportion to the part of
the hour it covers, for every forecast type (for the hour going on, the part of the minutes left). Everything that reads the forecast uses it: the rules, the optimiser,
the house reserve and the storm warning. Nothing else changes in the economics: BattMind charges for the period only
where that pays off (the price difference after the loss, the wear and the minimum profit), and otherwise the house
buys the power from the grid in the period. If the solar forecast has a surplus in an hour of the period, the
extra uses that surplus first, because the surplus is what the sun leaves after the normal use. If the extra uses up
the surplus, the plan counts only the part of the extra the sun does not cover from the battery or the grid. The
storm warning, the battery line without the sun and the published consumption forecast keep the house's whole use.

`sensor.<prefix>_extra_consumption` is *No period*, *Planned* or *Active*. Its attribute `table` (shown on the
dashboard) lists the hours of the period that are not over: the normal forecast, the forecast with the extra and
what the plan does in the hour (battery, grid, grid charging, sale or sun), with how much the battery covers, how
much the plan charges from the grid before the period starts (and in it), and whether the battery is used for the
period at all. Before a period starts, the table also shows the battery level the plan has when it starts and the kWh
that level gives the house. If a full battery holds less than the period uses, the table says so: the battery
then covers the dearest hours, and the house buys the rest from the grid. The same figures are in the attributes
`hours`, `normal_kwh`, `kwh`, `battery_kwh`, `ready_level`, `ready_kwh`, `grid_charge_kwh` (before the start) and
`grid_charge_during_kwh`.

The table also shows the price difference of the function. The optimiser makes a second plan for the same hours
with the normal consumption only. Both plans are then run on the hours with the extra, because the extra is used
either way. The losses, the wear, the sale prices and the value of the energy left in the battery at the end are
counted as in any total of the optimiser. The attribute `cost` holds `with` (the plan that knows the extra),
`without` (the plan for the normal use) and `difference` (`without − with`). A difference under 0.05 in the price
currency (scaled like other amounts), in either direction, is shown as no noticeable difference. A larger negative
difference is shown as one: the optimiser also weighs the minimum profit, so its plan can cost more in money alone.
The rules have no second plan: the difference is only calculated while the optimiser controls the battery. It is an
estimate: the plan for the normal use is kept for the whole horizon, while BattMind really replans all the time.

The measured consumption of an hour with extra consumption is not a normal hour. BattMind keeps such hours out of
the consumption history (also when it fills the history from the long-term statistics), out of the solar surplus
history and out of the 48 hour correction above, so the forecast is normal again afterwards. The analysis does not
score the forecast of such an hour either. It remembers those
hours for as long as the consumption history keeps a day, also after the period is cleared. The period is not part
of a backup, and the [what-if simulator](what-if-simulator.md) does not use it.

### Learning the consumption

Until every hour of the day has at least **3 days** of consumption history, the forecast is too uncertain
to bet on. During that time BattMind doesn't sell from the battery and doesn't block solar charging (the
rules [Before the sun](rules/discharging.md), [Maximise profit](rules/selling.md),
[Sell excess kWh](rules/selling.md), [Buy to sell](rules/charging.md), [Max. age of kWh](rules/discharging.md)
and [Optimise solar charging](rules/solar.md) are treated as off, whatever their switches say), because both
count on the forecast being right. Grid charging and
normal operation run as usual. `sensor.<prefix>_current_charging_rule` shows *Learning the consumption
(x/3 days)* while it lasts. With the long-term statistics above this is usually over at the first start.

<p align="center">
  <img src="images/consumption-forecast.png" alt="Consumption forecast per hour with the average, EMA and trend forecast types" width="760">
</p>

### Solar forecast

The plan uses the **solar surplus**: solar production minus the house's consumption. Two sources are combined:

- **The forecast integration** (Solcast, Forecast.Solar or Helios Forecast): the forecast production minus the
  forecast consumption
- **Own history:** BattMind stores the measured surplus per hour and per weather score (cloud cover, UV and
  temperature from the weather forecast). For a forecast hour it looks up the hours with the same weather score

With both, the forecast integration counts 75 % and the history 25 %. When the history has no measurement for the
hour and weather score (or the scores next to it), the forecast integration is used alone instead of being averaged
with an unknown 0. Without a forecast for the hour, the history alone is used, so the forecast also works without a
forecast integration after a few weeks. An hour with neither a solar forecast nor a weather forecast (e.g. the hours
before now when the weather only has an hourly forecast from now on) counts as no sun.

**Correct the solar forecast with measured production** (a switch, on by default): BattMind always compares, hour by hour, the
production it measured with what the forecast integration said for that hour, taken before the hour started and never
corrected (an hour with a forecast under 0.1 kWh is not measured). With the switch on, the plan multiplies the integration's
forecast by what the sun gave over what was forecast in the last 14 days (today and the 13 before), between 0.25 and 1.5, before
the house's consumption is taken off. It needs at least 7 days, 20 hours and 10 kWh of forecast; with less the forecast is used
as it is. A grey spell would take days to show in 14 days, so the same figure is also made from the last 4 days alone (today and the
3 before; at least 3 days, 8 hours and 3 kWh of forecast), and the plan counts on the **lower** of the two, but only when the last days are clearly lower (under 90 % of the 14 day figure), so the ordinary swings of a forecast that is right on average do not move it (the figure then changes in one step, at least 10 %, and the plan is made again). A few sunny days never
raise it above the 14 day figure (counting on sun that does not come costs more than leaving some of it to the sale), and the last
days are only counted on once the 14 days have enough data for a factor of their own. A few dark days with a small forecast can lower
the figure for the next, clear day until that day's own hours are measured; sun that is cut (see below) also counts as low, and
faster than in 14 days, so turn on the setup option if your system limits its export. An hour with a lost solar sensor is left out (a sensor that reads 0 W counts). Normally every other hour counts
as it is, also with a sell price of 0 or below or a full battery, because the power is then just sold and the sun is not
cut.

**A system that limits its export** (zero export or an export cap) can cut the sun instead of selling it. On such a
system, turn on *The system limits export* in the setup (**Configure → Solar panels, weather and storm warning**). The
factor then also leaves out the hours in which the battery was full for a part of the hour, solar charging was blocked,
the battery was stopped or it was forced to sell, and the hours that can't be judged (battery level readings missing,
what BattMind published not recorded for most of the hour, or a
[test of your automation](actions.md#test-your-automation)). BattMind notes this for every hour whether the option is on
or not, so turning it on works on the hours already measured; hours measured before BattMind noted it still count until
they are older than 14 days. It does not catch every curtailment: not while the battery charges at its
maximum power, not an export cap that bites before the battery is full, and not curtailment at negative prices, except the hours of BattMind's [export stop](actions.md#export-stop-at-negative-sell-prices),
which are always left out. The
plan also still counts on surplus being sold. On a sunny stretch so many hours can be left out that there is too little
data, and the forecast is then used as it is.

With Cable Juice Planner installed, the same option is the gate for its *Look for solar power the inverter holds back*:
BattMind is the master (it is the house part): CJP only tests (starting at the lowest step) when this option is on, and
then tests whatever CJP's own option says (it is not shown when BattMind is installed). With the option off CJP
never tests. Set it up once in the setup; a change takes effect when CJP is reloaded.

A new forecast integration starts the measuring again. The weather history is already measured and is not corrected, the solar chart of the
dashboard shows the integration's forecast as it is, and the [What-if simulator](what-if-simulator.md) does not use the
correction. The attribute `solar_correction` of the action sensor shows the factor and the hours it is made from.

<a id="be-cautious-with-the-solar-forecast"></a>

**Be cautious with the solar forecast** (a switch under *Solar*, off by default, only with a forecast integration): the plan counts on
less sun than the forecast says, and the further ahead an hour is, the less it counts on. Nothing is taken off the hour going on, half of
the deduction 24 hours ahead and all of it from 48 hours ahead. It counts from now and not by calendar day, so the caution about
tomorrow's sun is still there after midnight, when the battery is charged in the cheap hours. The full deduction is:

- **Solcast:** down to its own low estimate for the hour (`pv_estimate10`), which the sun is expected to beat 9 times out of 10
- **Forecast.Solar, Helios Forecast, and a Solcast hour whose low estimate is missing or can't be right** (negative, or above the
  estimate itself): 40 % of the production

The own history for the same weather gets the same deduction. The house takes the sun that is left first: in an hour where the
deduction takes the whole surplus, the plan still counts on that sun for the house and only on the rest from the battery or the
grid. The plan then charges more from the grid and keeps more in the battery before the
sun. It **can cost money**: when the sun comes anyway, you have bought power you did not need, and more of the sun is sold, perhaps
at a low price. With less sun expected there also seems to be more room in the battery, so with *Buy to sell* on the plan can buy
more to sell later. The plan's amounts and the [expected bill of the month](dashboard-analysis.md#expected-electricity-bill-this-month)
are calculated with the cautious figure too.

The same thing is not deducted twice together with *Correct the solar forecast with measured production*. The 14 day figure says how
far off your forecast usually is, so it counts first and the caution is taken off the corrected forecast. When the plan counts
on the lower figure of the last 4 days, that figure and the caution guard against the same thing, and only the **larger** of the two
deductions counts. What BattMind measures (the correction and the forecast accuracy on the analysis page) always uses the forecast
without the caution, so the switch never teaches BattMind that the forecast was wrong.

What to expect of it: in a simulation (6 kWp, a 10 kWh battery, 8 days at a time in four seasons, planned again every third hour) the
days with less sun than the plan counted on, seen from the afternoon before, fell from about 42 % to 28 %. It cost about 0.03 kr a day when
the forecast was right and 0.04 kr when it was too low. When the forecast was 40 % too high, the difference (0.01 kr saved) was too small to
tell from chance. The bill was about 1.5 kr a day. With the correction on as well it cost 0.04–0.05 kr a day, and in a grey spell there was no
difference that could be measured. So do not expect it to save money. The weather and the prices of the simulation were invented: the figures show
the size of the cost, not what it will be for you. Turn it on if you would rather have a little too much in the battery than too little.

While the switch is on, the settings show how much solar surplus the forecast gives for each day and how much the plan counts on, and the
overview says it for today and tomorrow. The attribute `solar_caution` of the action sensor has the same figures. The
[What-if simulator](what-if-simulator.md) does not use the switch.

Solcast gives the production per hour in the `detailedHourly` attribute of its day sensors. Forecast.Solar and Helios
Forecast are read from the forecast they give the Energy dashboard (energy per period, keyed by time), turned into
the same hourly rows:

- Helios Forecast keys a value by the **start** of its hour. Forecast.Solar (its periods run between the sunrise, the
  whole hours and the sunset) keys a value by the **end** of its period before Home Assistant 2026.11 and by the
  **start** from 2026.11; BattMind reads it the way your Home Assistant gives it. The first value (before 2026.11) or
  the last one (from 2026.11) has no known start or end and is not used.
- The energy of a period is spread over the time it covers and added up per hour of the Home Assistant time zone. On
  the day the clocks go back, the hour that occurs twice gets the energy of both; the hour skipped in spring gets none.
- Only hours the forecast covers completely are used. A missing hour, a value that is not a number or is negative,
  and a partly covered hour at either end of the forecast are not counted as a forecast of 0: they are planned from
  the weather forecast and the stored solar history. An hour with neither counts as no sun.
  Values more than a day old or more than 16 days ahead are ignored.
- Forecast.Solar has one entry per roof plane. The planes listed together with the selected one as the forecast of a
  solar source in the Energy dashboard are added up, only for the hours every plane covers; a plane that is not
  loaded means no forecast until it is.

Helios Forecast learns from your own production and Forecast.Solar does not; both are blended with the history in
the same way as Solcast.

In an hour with solar surplus the sun covers the house, so the battery isn't planned to discharge in it.

### Prices

Buy and sell prices per hour (or per 15 minutes) from Energi Data Service, Strømligning, Energy Price
Forecast and/or a spot forecast integration, incl. tariffs and sell fee (what you buy is valued less the *Refund*). Energy Price Forecast has no tariffs in its prices: the sell price is
the price of its sell sensor (the wholesale price, required: the retail price is higher than what a sale pays) less the sell fee.

**Energi Data Service without its tariffs.** When Energi Data Service cannot fetch its tariffs, its prices come without them, and while
it is fetching, the tariffs can look complete although the prices lack them. BattMind therefore compares today's and tomorrow's prices
with the last good ones it has:

- An hour that already has a good price keeps it.
- Other hours get the missing tariffs from the last complete read, for up to 31 days. Such a price is marked `:corrected`. It is used for
  the plan and the export stop, but it is never stored as a published price.
- Without a good price or known tariffs, the hour has no price from Energi Data Service. The price history or another provider fills it.
- When the tariffs are back, the new prices are used at once.

How the read is judged:

- No grid tariffs shown: Energi Data Service has added no tariffs at all.
- Otherwise the prices lack the grid tariff, the additional tariffs or both when the difference to the good prices is that amount in at
  least 4 hours and three quarters of the hours compared. The tolerance follows the decimals you chose in Energi Data Service.
- Grid tariffs shown, additional tariffs missing and too few good prices to compare with: only the hours with a good price have one.
- Tariffs that look complete while the prices lack them for more than 24 hours: the prices are taken as they are.
- No tariffs shown at all (turned off in Energi Data Service): the prices are taken as they are.

A separate sell sensor is judged on its own. The good prices and the last tariffs are kept over a restart, and the start and the end of
such a period are logged.

Limits:

- On a day when the tariffs change (1 January, for example), a fetch that fails can go unnoticed, because the new prices are compared with
  the old tariffs. The too low prices are then used until the tariffs are back.
- An own cost template in Energi Data Service that uses the tariffs can hide the difference in the same way.
- Home Assistant's history keeps the sensor's own prices without the tariffs. The what-if and the analysis are less accurate for those hours.

**Spot forecast integrations** (Spot Forecast, Elprisprognos, Wattcast) give a wholesale price: the buy price is the spot price ×
(1 + VAT) + surcharge, both from the fee page with no default (without them there are no prices), and the sell price is the
spot price less the sell fee (Wattcast's ct/kWh is read as euro). The published prices are real; the forecast follows them
from tomorrow on, and today's hours without a published price are not planned. The recorded state of these sensors is not used.

**Providers of your own published prices** (EPEX Spot, GE-Spot, Octopus Energy, Nord Pool) give the buy price of the sensor as it is (the
VAT, surcharge and fees are the user's, set in the integration); the sell price is the wholesale price of a second sensor, a field of the
same sensor (GE-Spot) or the export rates (Octopus Energy), less the sell fee, and 0 less the fee for Octopus without an export tariff.
They give today and tomorrow, no forecast, and stand before the estimating providers: a provider with a forecast fills the days after. An hourly
price is repeated over the quarters of the hour when another provider has 15-minute prices (one common interval for the whole plan), so the
quarters of a later provider never fill a slot of it.

**A market without published prices** (Energy Price Forecast in Finland, Great Britain, SE1/SE2 and others) needs
the own price source of Energy Price Forecast (a Nord Pool or ENTSO-e sensor), which gives it published prices from
midnight: with only a forecast, today has no price before the present, so the price page refuses the sensor, and an existing setup gets a repair when a sensor has had only a forecast for at least an hour (it goes by itself when published prices are back). A
forecast never fills a slot that has a real price, also not one of another provider with other periods, and only
real prices are stored in the price history. A forecast day with 15-minute sell prices (Strømligning) is planned per
quarter: each quarter sells at most a quarter of the hour's energy.

**Two price integrations with different intervals.** The providers can have different interval lengths
(Strømligning's buy price is hourly, Energi Data Service's is every 15 minutes). BattMind puts all prices on one
common interval: the finest one they all fit on (the greatest common divisor of the interval lengths, for example 15
minutes for hourly plus 15 minute prices, 5 minutes for 10 plus 15 minute prices). A price that covers a longer
interval is repeated over every slot of it, and each slot gets the price of the first provider that has one
(Strømligning before Energi Data Service, real prices before forecasts). So an hourly price covers its whole hour:
it is never mixed with the other provider's quarters inside that hour. Charging and selling are planned per slot, but
the overview shows slots that follow each other as one window.

A price that is not a usable number (text, NaN or infinity) is ignored, and so is a sell price whose tariffs are
not usable numbers: the missing slot gets the price of the next price integration, an hour with no price at all gets
its price from the price history, and otherwise it has none. The plan is never made with an invented price: the
price before a missing slot is not repeated over it. The current price (what is shown and used right now) is still
the latest price before the moment.

**Money per slot.** Charging and selling are worth the price of the slot they happen in, never the price of one slot
for a whole hour. A charge hour of the optimiser (which plans whole hours on their average price) is put in the
cheapest slots of the hour that have not ended, each at its own price: a charge that needs only part of the hour
uses its cheapest quarters. When the prices differ within an hour, the booking of the hour adds up every slot: what was charged,
used and sold in it times its price. (With the same price on every slot, an hourly price, the hour is booked as one.)
Where only the hour is known, it costs the average of its slots: what using the battery saves in an hour of the plan,
the value of the solar forecast, and the stored price history.

**Forecast prices** (e.g. Carnot) get a small adder of 0.033 kr per day ahead, so the plan prefers known
prices: a forecast buy price is raised and a forecast sell price is lowered, so buying and selling look a
little worse than at a known price. (With a fixed solar sell price a sale is worth the fixed price minus the
hourly price, so there the hourly sell price is raised instead.) The same sell price is what the solar surplus
that is not sold is worth, so on forecast days energy stored from the sun looks a little cheaper. With the switch *Correct the price forecast* on (default, *Settings → Forecasts*), they are also corrected with how far off the
forecast was the last 30 days for that day ahead: if the forecast 2 days ahead was 0.15 kr too high on
average, the plan subtracts 0.15 kr. A day ahead is only corrected after 7 days of measurements, and by at
most ±0.50 kr. The [price forecast analysis](dashboard-analysis.md#price-forecast) shows the measurements
and the correction used.

**Prices in another currency.** The amounts above (and the small limits of the planner, such as the 0.01 kr a
sale or a charge has to earn at least, and the smallest saving that gives a score) are chosen for Danish
kroner. When BattMind is set up, and again each time its options are saved, it reads the unit of the price
sensor (e.g. `EUR/kWh`) and stores a *price scale*, so these amounts follow the currency: with euro prices the
adder is about 0.0045 € per day, the correction limit about ±0.07 € and the smallest gain about 0.0013 €, and
prices are rounded to 3 decimals instead of 2. What you enter yourself is never changed. For a new installation
the *Sell fee* and the *Wear cost* suggested on the page *Refund and fees* (after the price pages, so they are shown
in the currency of the prices: 0.013 € wear with euro prices) and the starting values of the two *price rise*
thresholds follow the currency (an import or a restored backup keeps its own values), so after changing to prices
in another currency, check the *Sell fee*, the *Wear cost* and the thresholds yourself. A sensor without a known unit leaves the scale as it is (kroner for a new
installation), and Home Assistant's own currency setting is not used for this. The price pages of Energi Data
Service, Energy Price Forecast and the spot forecast integrations refuse a sensor in cents or pence (and Energi Data Service, Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot and Nord Pool one per MWh or Wh, Energy Price Forecast one per Wh; Energy Price Forecast converts a price per MWh to kWh; Wattcast gives ct/kWh and is read as euro). A sensor that gets such a unit after the setup gives no prices (the planner uses the stored prices instead, a repair names the sensor, and its recorded history is left out of the what-if). The forecast sensor of Wattcast says its unit too (`forecast_unit`): in another unit than ct/kWh it gives no prices, with a warning in the log and no repair. Every price sensor must be in the same
currency (a backup provider in another currency is refused). The rates are rough: they only
set the size of the limits, no price is ever converted between currencies. Currencies worth much less than a krone (CZK, HUF, ISK, UAH)
are recognised by their code (`HUF/kWh`), CZK, HUF and UAH by their symbol too (`Ft/kWh`); a bare `kr/kWh` is kroner, also in Iceland. The amounts you
enter yourself are never scaled, and the limits of those fields (and of the floors and thresholds, whose starting values follow the currency) are high
enough for them. JPY, KRW, IDR, VND, RSD, MKD, ALL, TRY and MDL are recognised too (by their code, and ₩, ₫, ₺ by their symbol),
with rough scales of 2.6 to 3600. Other currencies not in the table keep the scale of kroner (1.0): the money limits of the planner are
then those of kroner, but the amounts you enter yourself still work. An entry made before keeps its scale (1.0) until its options are saved once.

BattMind also keeps its **own price database**: every day the buy and sell prices from the price
integration are stored per hour of the day and weekday (only real prices – never the estimates below). It
is used when prices are missing:

- **Hours without a price:** every hour of the plan (days to plan) that the price integration has no price
  for gets the forecast of the same hour and weekday from the database. Without a price forecast (e.g.
  Carnot), the published prices usually end tomorrow at midnight, and the rest of the plan uses the database.
- **The price integration is offline:** the last prices are kept for 2 hours. After that BattMind plans
  the next 7 days with prices from the database, so the battery keeps working until the integration is back.
- **The cost of the energy in the battery** for hours where the price integration has no price any more.
- **The value of the solar surplus** in the solar forecast from the stored history.

An hour with neither is no free hour: it has no price. Its consumption still counts in the battery level forecast of
the rules, which rank it after the priced hours and never charge because of it; the optimiser leaves it out of its
calculation.

The hours with prices from the database are listed under *Using offline prices for some hours* in the
overview. The database is part of the [backup](https://github.com/dezito/BattMind-Integration/blob/main/README.md#backup-export-and-import-of-data) and is
imported from the PyScript version.

## The cost of a kWh from the battery

All decisions compare a price now with what a kWh from the battery costs. It is made of three parts:

1. **The energy itself.** A grid kWh costs the buy price it was charged at. A solar kWh costs what it
   would have been sold for – that is what you give up by storing it. BattMind keeps a running average
   of what is in the battery: the charges of the history, newest first, until they hold what the battery
   holds. Before the charging history has a price, it is estimated the same way from what the sensors
   measured as far back as BattMind keeps their readings (about two days); an hour whose price is not
   known is left out of that average. Without a priced charge it is the price of the cheapest hours of the last
   24 hours, and without any price there either the highest known buy price, also of the coming hours: the energy
   is never counted as free.

   **When the history only covers a part** of what is in the battery (typically just after the installation),
   the rest gets its own price: that of the charges the sensors measured in hours the history has nothing of
   (also the hour that is running; an hour under 0.05 kWh counts as standby), else of the cheapest hours of the
   last 24 hours. Example: 6 kWh in the battery and a history of 2 kWh at 0.50. The other
   4 kWh were measured at 2.00, so the battery energy costs (2 × 0.50 + 4 × 2.00) / 6 = **1.50** before loss
   and wear. Without any price for the rest, or without a reading of the battery level, the price of the history
   is used for all of it. The
   [what-if simulator](what-if-simulator.md) has no measurements and always uses the price of its history.

   **Sun and grid:** the house always takes first – all of it, also a car and other consumers the forecast
   ignores. Only what is left of the sun goes into the battery; the rest of a charge comes from the grid.
2. **Loss.** The configured (or measured) round trip loss. 1 kWh out of the battery costs
   `price ÷ (1 − loss)`. The loss is split evenly between charging and discharging: with 10 % loss,
   5 kWh from the grid become 4.74 kWh in the battery and 4.5 kWh back out.

   Separate charging and discharging efficiency curves can replace that split. Each curve maps AC power
   in W to efficiency in percent. BattMind measures them itself from the battery power and the changes
   of the battery level (see [Battery efficiency](dashboard-analysis.md#battery-efficiency)); a curve
   entered in the setup takes precedence over the measured one. BattMind interpolates linearly between
   points and uses the nearest endpoint outside the range. The whole-period optimiser evaluates the
   efficiency at its actual planned power (in the hour that is going on: the average power over the
   part of the hour that is left); the rule planner and cost calculation use the efficiency at
   the configured maximum power. Until a power step has enough measurements, the round-trip model above
   is used.
3. **Wear** per kWh taken out.

**Example** with 10 % loss and 0.10 kr/kWh wear:

| Charged at | Energy | Loss | Wear | Cost of 1 kWh out |
|---|---|---|---|---|
| grid, 0.80 kr/kWh | 0.80 | 0.80 × 0.1 ÷ 0.9 = 0.09 | 0.10 | **0.99 kr** |
| solar, sold for 0.40 kr/kWh | 0.40 | 0.04 | 0.10 | **0.54 kr** |

So charging from the grid at 0.80 only pays when the energy is used in hours that cost more than 0.99 kr –
plus the **min. profit per kWh** you have set.

In the charging history every kWh out of the battery costs that price. What it covers of the house's use saves
the buy price (what would have been bought), and what goes beyond the house is sold at the sell price. Example:
the house uses 1.5 kWh and the battery gives 0.3 kWh of it, energy that cost 2.00, at a buy price of 3.00:
0.3 × 3.00 − 0.3 × 2.00 = **0.30 saved**.

The overview shows what the energy in the battery has cost right now, split into energy, charging loss and wear:

<p align="center">
  <img src="images/battery-level-costs-and-plan.png" alt="Battery level costs and the charge/discharge plan in the overview" width="380">
</p>

### What a kWh in the battery is worth now

Below the cost, the row **💎 Value now per kWh** shows what one stored kWh is worth to the plan right now. BattMind compares the plan
with the plan the optimiser would make with 1 kWh less in the battery: the difference is what that kWh saves or earns, after the
discharging loss and the wear, and with the real sell price of your setup for what is sold. **Min. profit per kWh** is not taken off,
because it is not money you pay. (In a battery over 50 kWh the step is 2 % of its size.) The price in brackets is what the same kWh
has cost, with the charging loss but without the wear, so the two can be compared.

**Example** with 10 % loss and 0.10 kr/kWh wear: the last kWh in the battery covers the house at 2.00 kr/kWh. 0.95 kWh of it
comes out, so it is worth 0.95 × 2.00 − 0.95 × 0.10 = **1.80 kr**.

The value is often close to the price of the cheapest coming charge, because one kWh less now only means charging one more then. It
can be below 0, for example when the energy takes the room of sun that would otherwise be sold at a negative price.

It is information only and changes nothing in the plan. It shows **–** with the reason when it is not known: less than that 1 kWh (or
2 %) to use, no prices, no battery level, when the rules control the battery instead of the optimiser, or when the kWh is not used
before the plan ends (then its value would only be an estimate). It can also be unknown because the two plans can't be compared
exactly, or because the last calculation failed: the value of an older plan is never kept.

## The rules of thumb BattMind always keeps

- **Solar first.** Solar surplus charges the battery before the grid. Grid charging may not take charge
  power the sun uses in that hour, nor the room the sun fills later. The one exception: when the solar that
  would be pushed out is sold for more than the grid kWh costs (e.g. at negative buy prices).
- **One thing per hour.** The battery never charges and discharges in the same hour. If an hour has both
  a charge and a sale, the charge wins.
- **No more charge than the battery takes.** Where the battery charges more slowly (nearly full), the plan counts on
  what it has measured the battery takes: see [charging power by battery level](dashboard-analysis.md#charging-power-by-battery-level).
- **No more sale than the battery gives.** Where the battery discharges more slowly (nearly empty), the plan counts on
  what it has measured the battery gives: see [discharging power at a low battery level](dashboard-analysis.md#discharging-power-at-a-low-battery-level).
- **The profit requirements follow the energy out of the battery.** **Min. profit per kWh** applies to
  every kWh discharged (used in the house or sold), so grid charging is only planned when that discharge
  pays. **Min. total profit** and **min. kWh for export** apply to every sale to the grid when it is planned (a
  sale the battery's pace cuts later is only checked on min. kWh again: see
  [discharging power at a low battery level](dashboard-analysis.md#discharging-power-at-a-low-battery-level)).
- **The horizon follows the plan.** With a big battery or a low consumption the energy lasts days, so the
  rules look until the battery is empty or full again – not only until midnight (unless
  [use midnight battery level](rules/selling.md#use-midnight-battery-level) is on).

## Rules and optimisation

There are two ways to decide what the battery does each hour:

- **The whole period optimisation** (default) calculates the cheapest action for every hour of the whole
  plan at once. The rules still run alongside it: each action the optimisation chooses is shown as the rule
  it corresponds to, and a rule switched off forbids that kind of action. See
  [Whole period optimisation](rules/optimizer.md).
- **The rules** run one after another and build the plan step by step. They control the battery when the
  optimisation is switched off, and they are the fallback if it fails.

### When the rules control the battery

With *Control the battery with the whole period optimisation* off, the plan is built like this:

1. **The starting point:** the battery may discharge in every hour, and it charges only from solar.
2. **Charging and holding back**, day by day, in this order:
   1. 🚫 [Profit only](rules/discharging.md#-profit-only) – blocks discharging where the battery's energy costs more than the price
   2. 🎁 [Negative prices](rules/charging.md#-negative-prices)
   3. 💸 [Cheapest periods](rules/charging.md#-cheapest-periods) (incl. *fill up*)
   4. 🔥 [Most expensive periods](rules/charging.md#-most-expensive-periods)
   5. 🩹 [Required before max level](rules/charging.md#-required-before-max-level)
   6. ⏳ [Prioritise by energy cost](rules/discharging.md#-prioritise-by-energy-cost)
   7. 💯 [Full charge](rules/charging.md#-full-charge), only when it is due (no switch). It runs once more
      after the selling rules, because a sale can lower the levels it has to lift
3. **Selling**, day by day, in this order:
   1. 🌄 [Before the sun](rules/discharging.md#-before-the-sun)
   2. 🤑 [Maximise profit](rules/selling.md#-maximise-profit)
   3. 📤 [Sell excess kWh](rules/selling.md#-sell-excess-kwh)
   4. 🔁 [Buy to sell](rules/charging.md#-buy-to-sell)
   5. 🕰️ [Max. age of kWh](rules/discharging.md#-max-age-of-kwh)
4. 🎛️ [Optimise solar charging](rules/solar.md#-optimise-solar-charging) moves solar charging to the cheap
   solar hours.
5. ⏰ [Battery level target](rules/charging.md#-battery-level-target), only while it is on: the cheapest hours before the time
   are changed (a sale is cancelled, the energy is held, or the grid charges) until the level is there in time.

The [hours you have chosen](rules/charging.md#-choose-an-hour) to charge in are booked before the first rule, so the rules only buy
what is still missing. No rule books a charge from the grid in a [quiet hour](rules/charging.md#-quiet-hours) or in an hour you have closed.

After every rule the battery level forecast is recalculated, so the next rule builds on what the earlier
ones planned. The order matters:

- **Earlier rules come first.** A charge hour that *Cheapest periods* has filled only has the remaining
  charge power left for *Most expensive periods*, and *Maximise profit* only sells what the charging
  rules have put in the battery.
- **Each rule only sees the plan so far.** A sale doesn't make an earlier charge rule charge more, and a
  rule can't undo what an earlier rule decided. This is the main difference from the optimisation, which
  weighs all hours against each other at once.
- **A rule switched off is simply skipped.** With every rule off, the battery runs in normal operation
  (`discharge_allowed`) all the time and only charges from solar.

The optimisation is still calculated, so the overview can compare the rule plan with it.

### A full charge now and then

Some LFP batteries need to reach their maximum level regularly. With *Recommended full charge every*
above 0, and more days than that since the battery last reached its maximum level (minus 1 %), the plan
charges it from the grid in the cheapest hours before the end of tomorrow (or today, when it is a day
overdue). This is the one grid charge that is not planned for a profit: it needs the prices up to the
deadline and ignores min. profit per kWh, but the sun still goes first. See [Full charge](rules/charging.md#-full-charge).

### A battery level at a fixed time

BattMind finds the cheapest plan by itself. If you need energy in the battery at a certain time, *Battery level target* makes
sure the battery is at e.g. 80 % by 06:50 every day. That forces the plan and normally makes it more expensive: the plan
overview shows by how much, compared with the plan without it. See
[Battery level target](rules/charging.md#-battery-level-target).

## From plan to action

Every *Planning interval*, the action for now is chosen in this order. A charge or a sale is planned for its price
period: with 15-minute prices a charge planned for 03:30 runs from 03:30 to 03:45, not from 03:00. An hour with one
price period (hourly prices, or an hour filled from the price history) is charged the whole hour. When a buy or a sell
price period starts at a whole 5 minutes the *Planning interval* misses (a quarter with an interval of 10 minutes, for
example), there is an extra run then, so a planned period starts and ends on time; the plan is made again when a new
price period has started, so what an ended period did not charge can be booked in the rest of the hour. Price periods
start at whole 5 minutes (15 minutes, 30 minutes or an hour); a period of 6 or 12 minutes gets no extra runs. The price
period going on can only take what is left of it: at 03:40 the quarter 03:30 takes a third of a quarter's charge, and at
03:30 on hourly prices the hour takes half an hour's (less the sun of its minutes left). The least a charge takes is
scaled the same way, so a charge is not dropped in the last minutes of its period for being small; a rule whose own
limits (*min. kWh for export*, *min. total profit*) what is left no longer meets can still end it a few minutes early.
*Most expensive periods* skips a period going on with too little left to be worth a session and still books the later
periods.

| Priority | When | Action |
|---|---|---|
| 1 | the current price period is a planned charge | `grid_charging` |
| 2 | the current 15-minute period is a planned sale | `force_discharge` |
| 3 | the battery may discharge in this hour (also when it uses old energy, see [max. age of kWh](rules/discharging.md#-max-age-of-kwh)) | `discharge_allowed` |
| 4 | solar charging is blocked in this hour | `blocked_solar_charge` |
| 5 | none of the above: the energy is saved for later | `force_solar_only_charging` |

What each action should make the inverter do is described under [Actions](actions.md).

## When something goes wrong

- **Prices missing:** single hours are filled from the [price database](#prices). If all prices are gone,
  BattMind keeps the last prices for 2 hours, then plans entirely with the database.
- **A rule fails:** the other rules still run, and you get a notification with the error.
- **The battery level target can't be reached in time:** the plan comes as close as it can and the overview shows the level to
  expect. It is never dropped.
- **The battery level target is missed because of the quiet hours or an hour you have closed:** the overview says so, and you get one
  push notification.
- **An hour you have chosen to charge in can't charge** (the battery is full, the main fuse has no room, or the temperature stops the
  battery, for example): nothing is charged in it, and the overview says why.
- **A full charge can't be reached before the deadline** (for example too little charge power or too little
  time): the overview says so and drops it. Without prices up to the deadline it waits instead. With grid
  charging unsupported by the inverter the full charge is simply off. Solar charging is not blocked before
  the plan has reached the full charge (after that, the plan may block it again), and a full charge the sun
  reaches on its own counts. With
  *Days to plan* of 1, only a full charge that is a day overdue is planned.
- **The optimisation fails:** the rules control the battery.
- **The whole calculation fails:** after the second failure in a row a forced mode (charge from grid, forced
  discharge, solar charging only or solar charging blocked) is replaced with normal operation (*Discharge
  allowed*), or with *Stop battery* when the battery temperature is unsafe or unknown. Other actions are kept, and
  so is an [automation test](actions.md#test-your-automation) that is running. Charging from the grid ends at the first failure in a
  [quiet hour](rules/charging.md#-quiet-hours) or an hour you have closed, unless the last plan needed the hour. Under a storm warning normal operation lets
  the house use the stored energy too. After 3 failures in a row the integration is reloaded.
- **The battery level is lost** (no number for 2 hours): the plan counts on 100 %, and nothing is sold from the
  battery.
- **The battery level is not possible:** a reading the battery cannot have reached is not believed. The rules, in order:
  - A reading up to 2 points outside 0–100 % is set to 0 or 100 %. Further out is no level at all.
  - An exact 0 % reading from a believed level above 5 % is held, whatever the time since that level, the power and the
    battery size. A battery does not empty in the time a sensor takes to report.
  - After a believed 0 % any reading is believed at once, so a real recovery is followed straight away.
  - Any other reading is believed when the battery size and its maximum charge or discharge power allow the change since the
    believed level's row, or since the level was lost when a gap came between. The allowance has a margin of 20 %, 2 points and
    15 minutes for a sensor's lag. A slow sensor is judged by what the battery could do between its readings.
  - BattMind waits until the sensor has shown the new level for 10 minutes in total; time without a reading does not count.
    The count goes on over all held readings, whatever their values, except that a change between exact 0 % and any other
    level starts it again. A real level that keeps moving is therefore believed at the latest after 10 minutes, and a flapping
    0 % and other value keeps the last believed level until it settles.
  - If the last believed level was lost more than 2 hours ago, a held reading counts as no level, so a sale does not rest on it.

  While a reading is held, the plan uses the last believed level, and the battery level measurement shows no number, as for a
  lost sensor. The plan follows the level at the next planning run after the 10 minutes (the default interval is 5 minutes,
  up to 30); nothing extra is scheduled at the end of the hold.

  During a hold the automation test does not start: its level step is not tested until the level is believed.
