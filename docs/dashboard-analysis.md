# Dashboard and analysis

With **Dashboard in the sidebar** on (default), each BattMind instance gets its own dashboard, e.g.
`/battmind-dashboard`. It is built on every startup from your setup: cards for price providers and a solar
forecast you don't use are removed. You choose the **Sidebar icon** of each instance when you add it (default
`mdi:home-battery`) and can change it under **Configure → General**.

The dashboard needs no extra HACS card: its charts, tables, headings, status and progress cards come with the
integration, and the rest is Home Assistant's own cards and badges. Tables on the overview and analysis pages have no
visible row or column borders, and every other table row is slightly shaded, starting with the first row (not in a
table with a single row), also inside a group of hours.

## Overview

<details markdown="1">
<summary>Screenshot of the whole Overview page</summary>

<p align="center"><img src="images/dashboard-overview.png" alt="The whole Overview page of the BattMind dashboard" width="100%"></p>

</details>

| Card | Shows |
|---|---|
| **Battery level forecast** | the forecast battery level for the plan, with the planned 🟢 charging, 🟡 discharging, 🔴 stop (solar only) and forced discharge. Under it, the plan boxes: the next charge (its start and its price periods with charging, counted in the price provider's interval: quarter hours on 15-minute prices, hours on hourly prices) or sale (its start and length), the highest level and the cheapest three hours of the real prices with their price per kWh (none when only forecast prices lie ahead) |
| **Electricity prices** | the buy price incl. taxes less the *Refund*, the sell price, the price forecast and the solar forecast (drawn only for Solcast). The title shows 🔵 lowest, 🟢 average and 🟣 highest price. A warning with a restart button appears if the price integration is down |
| **Charging history** | each charge and discharge with its rule, kWh and price, and totals per month, with the emoji explanation below it |
| **Needs your attention** | what is wrong and since when, only while [something needs you](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention) |
| **Overview** | the key figures of the period, the plan per day (the hours of the day as squares, and a row per stretch of hours with its reason and the battery level; click a row to see the numbers), the full bill of the period (each day starts with a line) without/with the battery (with [Cable Juice Planner](cookbook.md#together-with-cable-juice-planner-ev) also the cars' planned charging and the bill incl. the cars), and the solar forecast per day, with a sentence about the sun for today and tomorrow (see [The sun in words](#the-sun-in-words)) |
| **Status** | the battery level as a gauge with its power, and the house consumption, solar production, current buy price and `sensor.<prefix>_analysis` as values beside it; tiles for the savings today, this week and this month, and the next charge or sale. Rows whose entity is not configured are left out |

| Battery level forecast | Electricity prices |
| --- | --- |
| ![Battery level forecast with the planned charging and discharging](images/home-battery-soc-forecast.png) | ![Electricity prices with sell price, price forecast and solar forecast](images/electricity-prices-per-hour.png) |

| Status | Battery level costs and plan | Charging history |
| --- | --- | --- |
| ![The status card with the battery level gauge, power, savings and the next charge](images/overview-status.png) | ![Battery level costs and the charge/discharge plan](images/battery-level-costs-and-plan.png) | ![Charging history](images/charging-history.png) |

At the top: **Force planning** recalculates the plan now. Below the charging history is the emoji explanation – see [Emojis](emojis.md).

The charging history has a last column **🧾**: what the house's use (the house meter without the ignored consumers, for example a car)
would have cost in the hours of that session if it had all been bought from the grid at the buy price. It is not the
savings: see [Solar panels and battery together](#solar-panels-and-battery-together) for what the solar panels and the battery each
saved. The plan's *Total details* has a column of its own on another basis (the expected use of the house without cars and ignored
consumers, see [Comparing the two](rules/optimizer.md#comparing-the-two)). Where the figure is not stored (an hour recorded before BattMind kept it, or an hour with a price interval that
had no price) it is estimated from the use of the hours at their buy price and shown with a ≈ in front of it (an estimate of an older hour cannot
separate the ignored consumers, so it is of the whole meter); a block of hours is an estimate when one of its hours is. It shows a dash when that cannot be done either (the use or the buy price of the hours is missing),
never 0. The line **Total** above the history and the table of the months under it have the 🧾 too (with ≈ in front when a row of it is
estimated). Only
hours where the battery charged or discharged are in the history, so the column is the cost of those hours, not of the whole day.

### The sun in words

With solar configured and *Solar surplus charging* on, the overview has one sentence per day for today and tomorrow, below
the table of the expected solar surplus. It is text only: it says what the plan already counts on and never changes it. For
example: *Today: the sun gives about 21.0 kWh of surplus between 09:00 and 16:00. The battery is full (100 %) by 12:00. About
12.0 kWh of surplus after that does not fit in the battery.*

| Part | Where it comes from |
|---|---|
| The sun's surplus and its hours | the plan's forecast of the solar surplus per hour (what is left after the house), the hours with at least 0.1 kWh. For today only the hours that are left |
| *To be cautious, the plan counts on about x kWh less …* | only with [Be cautious with the solar forecast](how-it-works.md#be-cautious-with-the-solar-forecast) on: the surplus of the forecast less the one the plan counts on, from 0.1 kWh. When the plan counts on none of it, the sentence of the day says so |
| *The battery is full (x %) by …* | the first sun hour whose battery level in the plan, at the end of the hour, is at the maximum level of the solar settings. The level is the plan's, so grid charging counts too |
| *The battery reaches about x % by …* | the plan's level at the end of the last sun hour, when the battery is not full |
| *The battery is already full when the sun comes* | the plan's level at the end of the hour before the first sun hour is at the maximum: there is no room for any of the surplus |
| *About x kWh of surplus after that does not fit in the battery* | the forecast surplus of the sun hours after the full hour, from 0.5 kWh |
| *Solar charging is held back …* | the hours the plan holds solar charging back to sell the surplus at a higher price: [Optimise solar charging](rules/solar.md), or the whole period optimisation. Whether the battery is filled later is not said |

The surplus is a forecast, so the sentence says *about*. The text does not say where the surplus that does not fit goes: it may be
sold to the grid, but a car charging with it (Cable Juice Planner) or a limit on the inverter is possible too, and a planned sale in a
sun hour lets the sun fill the battery again. The kWh in the sentence are the forecast of the hours that are left (for today) and
are not capped to the room in the battery, unlike the table above it, which is capped and counts the whole day. A day gets no sentence when there is no sun hour left, when solar
charging is off in the plan, or when the forecast does not cover all 24 hours of the day (an hour of a value would be a guess).

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/excess-solar-production.png" alt="The expected solar surplus per day with the sentences for today and tomorrow" width="380"></p>

</details>

## Settings

<details markdown="1">
<summary>Screenshot of the whole Settings page</summary>

<p align="center"><img src="images/dashboard-settings.png" alt="The whole Settings page of the BattMind dashboard" width="100%"></p>

</details>

All settings, in three groups under a heading of their own like the analysis, the most important first, each section with a **Read more**:

| Group | Section | Contents |
|---|---|---|
| Rules | Profit requirements | [min. profit per kWh, min. total profit, min. kWh for export, excluded sell hours, reserve for the house, larger reserve when the forecast is often off](rules/selling.md#profit-requirements) |
|  | Charging: cheapest hours | [cheapest periods, fill up, cheap price periods and their price increases](rules/charging.md) |
|  | Charging: other rules | [most expensive periods, required before max level, negative prices](rules/charging.md) |
|  | Charging: full charge | [recommended full charge every, last full charge](rules/charging.md) |
|  | Charging: battery level target | [battery level target, target level, ready by](rules/charging.md#-battery-level-target), with a warning that it normally makes the plan more expensive |
|  | Charging: quiet hours | [quiet hours, from and to, charge anyway when needed](rules/charging.md#-quiet-hours) |
|  | Charging: choose an hour | [the hours that are chosen, chosen hour, choice for the hour, and the buttons that use the choice and remove them all](rules/charging.md#-choose-an-hour) |
|  | Discharging | [profit only, prioritise by energy cost, before the sun, max. age of kWh](rules/discharging.md) |
|  | Selling | [maximise profit, sell excess kWh, buy to sell, use midnight battery level](rules/selling.md) |
|  | Solar | [solar surplus charging, optimise solar charging](rules/solar.md), and with a solar forecast [be cautious with the solar forecast](how-it-works.md#be-cautious-with-the-solar-forecast) with the surplus of the forecast and of the plan per day |
| Plan settings | Control | [whole period optimisation](rules/optimizer.md) |
|  | Extra consumption | [extra kW or %, from, until, reset, the status and a table of the hours with the normal and the new forecast and what the plan does, and the price difference to a plan for the normal consumption](how-it-works.md#extra-consumption-for-a-period) |
|  | Forecasts | forecast type, [choose the forecast type automatically](#forecast-accuracy), [correct the price forecast](how-it-works.md#prices), [correct the solar forecast with measured production](how-it-works.md#solar-forecast) |
|  | Battery | [enhance battery efficiency](#battery-efficiency), learn charging power by battery level, learn discharging power at low battery level, use measured battery capacity, [count standby use in the plan](#measured-standby-use) |
|  | Storm warning | [the storm warning and the hours the battery covers](rules/storm.md) (only with a storm warning sensor or a weather entity for the wind gusts chosen) |
|  | Expected electricity bill this month | a fixed amount per month for the [expected bill](#expected-electricity-bill-this-month), and the bill |
| Checks and help | Test my automation | [a switch that publishes each action in turn and a table of which ones the battery follows](actions.md#test-your-automation) |
|  | Price check, Solar forecast check, Problem or error? | the checks of the price providers and the solar forecast (the last only with a solar forecast chosen), the debug export and the export of the [history as CSV](history-csv.md) |

A group whose sections are all hidden (for example because the battery cannot run those rules) is hidden with its heading.

The plan is recalculated 5 seconds after a change.

## Analysis

<details markdown="1">
<summary>Screenshot of the whole Analysis page</summary>

<p align="center"><img src="images/dashboard-analysis.png" alt="The whole Analysis page of the BattMind dashboard" width="100%"></p>

</details>

What the battery earns, and how well BattMind plans. Everything is published on `sensor.<prefix>_analysis`,
except the [expected bill](#expected-electricity-bill-this-month), which has its own sensor.

The page is organised in groups, each with its own heading: **Results** (what the battery earns), **The plan** (how well
it was followed), **Forecasts** (the forecasts BattMind plans with, against what happened) and **Battery** (what BattMind
has measured about the battery), and last the **History**.

**Click a column.** On the analysis charts with columns, click a column to see its numbers: the other columns fade and a panel
above the chart shows the value of every series for that column (a series you have hidden in the legend is left out), the
change from the column before it and, in a stacked chart, the total (the net sum). A month or day that is still running says so
instead of a change, and the weekday chart, whose columns stand for weekdays and not dates, shows no change. Click the same
column again to see them all. A chart's card configuration can turn this off with `detail: false`, or on for a chart that is not
an analysis chart with `detail: true`.

The first time, the energy per hour of the last year is read from Home Assistant's **long-term
statistics** (the sensors need a `state_class`). Forecast errors, plans and scores only exist from the
first start, so those sections fill up over the first days.

The hourly energy BattMind records itself is the time weighted mean of the sensors: every state counts until
the sensor writes the next one. A battery that blinks between 0 and 5 kW for a few seconds on a full battery
is counted for those seconds only, not as an hour of charging. Days that were not measured this way are checked
against the long-term statistics, where the mean of an hour is the net power (charging and discharging in the
same hour count as their difference). Only a day with statistics of the consumption, the battery power, the solar
production and the ignored consumers for every hour is checked. When its charged or discharged energy differs by
more than 0.25 kWh, the sums of energy are replaced and the score of the day is removed: its hourly values are
gone and the statistics have no sell prices, so it cannot be scored again, and a wrong score is not shown. Other
days stay as they were recorded. The last two days still have their hourly values: those are corrected hour by
hour (from the hours that have statistics) and yesterday is scored again.
The hourly charging history of the last 48 hours is measured from the sensors' states in the same way, once
(its rules, its buy and sell price and the price of the battery energy of the hour stay as recorded, an hour that
cannot be measured is left, an hour that has no energy any more is removed, and the rules table of that day is
made again from the hours). Older charging history, the economy per month
for the older hours and the consumption history that forecasts are made from are not changed by this.

### Expected electricity bill this month

What the electricity is expected to cost this month, on `sensor.<prefix>_month_bill` (in the currency of your
prices). It is an estimate, shown with ≈, and only information: it never changes the plan.

| Part | What it is |
|---|---|
| So far | the hours that are over: every kWh the house bought at the price of its hour, less every kWh it sold |
| Planned | the hours of the plan that controls the battery, and the usual cost of the consumers that are not in the plan |
| Estimated | the days after the plan, and hours without a measurement or a price, at the usual cost of a day |
| Fixed amount | *Fixed electricity cost per month* (`number.<prefix>_month_fixed_cost`, default 0): your own amount, for example the subscription |

- **The prices** are the ones BattMind uses: what your price sensor and settings include of energy, tariffs, taxes and VAT, less the
  *Refund*; a sale at what it is worth to you. Subscriptions and other fixed costs are **not** in it, unless you enter them as the
  fixed amount.
- **What counts:** all that the house meter measures, also the consumers you have [left out of the consumption](getting-started.md).
  A charger on its own meter does not count.
- **A usual day** is the mean of the whole days of the last four weeks. The newest weigh the most, and weekends count on their
  own when there are at least 4 weekend days and 4 weekdays. Days with [holiday mode](how-it-works.md#holiday-mode) or extra
  consumption are on the bill, but are no usual days. The plan follows the holiday mode; the days after the plan count as usual
  days, because BattMind does not know when you come home.
- **Too few days:** with fewer than 7 whole days the sensor is unknown, and the attribute `reason` is `too_few_days`. You rarely
  have to wait for them: BattMind makes the days it has not recorded from
  [Home Assistant's hourly statistics](#from-home-assistants-statistics), also right after it is installed. The dashboard says how
  many days it has. While they are not all read, `reading_history` is true, and BattMind tries again every hour (up to 24 times after a
  start). The dashboard says so as long as there is no figure. A sell price that is not ready yet only holds back the hours that
  need it.
- **No sell price:** an hour that sold without a known sell price is estimated, not counted as sold for 0, and its day is no usual
  day. Those are the sunny days, so the days that are left would make the month too dear. When more than about 1 in 10 of the days
  is lost that way (the newest weigh the most), only the days since then count. With fewer than 7 of them the sensor is unknown
  and `reason` is `no_sell_price`. While `reading_history` is true the prices may still come; otherwise choose a sell price sensor under *Configure*, or wait until there are 7 days with a price. The
  dashboard says how many of the whole days have one. A sale of up to 0.05 kWh in an hour is the noise of the meters and needs no price.
  Days that sold beside a charger on its own meter without statistics count as lost in the same way, but there `reason` is
  `too_few_days`: they pass by themselves when BattMind has recorded 7 days.
- **More batteries on the same house sensor:** the sensor is unknown with the `reason` `other_batteries`. One battery entry does not
  measure what the other battery takes and gives, so the bill would be wrong.
- **Nothing missing counts as 0.** An hour without a real price or with a lost sensor, a day Home Assistant was off, or the days
  before Home Assistant had the data are estimated like a usual day. When it comes to 0.1 day or more, `data_missing` is true and the
  dashboard says how many days it is.
- **The range** (`low` to `high`) should hold about 8 of 10 months. It comes from how much your days differ, how much one day looks
  like the next, and how your cost has been moving. When it is wider than the amount itself, the dashboard says so: the amount is
  then only a rough guide. The section *Expected electricity bill this month* on the settings page shows the range too.
- The history you have [imported from a file](history-csv.md) is not used: it has no use of the house.
- The plan is careful with the sun: an hour where the sun covers only a part of the use counts with the whole use. So *Planned* is
  a little high on days with some sun, until the hours are over.

It is calculated after every hour, after the first plan of a start and when you change the fixed amount.

<a id="from-home-assistants-statistics"></a>

**From Home Assistant's statistics.** Once, after the installation or the update, BattMind makes the days of this month and of the last
28 days that it has no bill for:

- **What goes first:** the hours BattMind recorded itself, then the money it kept for a whole day before it recorded the bill, then the
  statistics. A recorded day is never replaced.
- **Only whole hours:** the house, the battery, the solar panels, the left out consumers and a charger on its own meter must all have
  a figure for the hour, and the buy price must be there. Otherwise the hour is estimated like the others that are missing. A solar
  sensor that is unavailable in the dark is no gap. A charger BattMind found itself from Cable Juice Planner and that has no
  statistics at all does not stop the hour: the house meter has what it took, except for an hour that sold while the charger is on
  its own meter.
- **The buy price** is the recorded one of your price sensor. **The sell price** is the recorded one too, made with fees and tariffs like
  the prices BattMind uses now. Where the tariffs themselves have no history, the ones of today are used, but only in the same calendar month, because they
  change at the turn of a month. An hour that sold before that is estimated.
- **It waits for the tariffs:** Energi Data Service can give prices without their tariffs for a while, for example after a restart.
  The sell prices of the past are only made after a read with all of them. If the sell price sensor stops having tariffs, past sales
  are left out for a month, also when the buy price sensor still has them. If BattMind has not seen the sell price sensor before, and only
  the buy price sensor has tariffs, it waits half a day to be sure. Recorded prices are used as they were: an hour in the past where the price sensor itself lacked its
  tariffs has too low a price.
- **It is close, not exact.** The statistics have the mean of the hour, so charging and discharging in the same hour cancel out. For the
  bill that is right as long as the price is the same in the whole hour. With prices per quarter it is an approximation, and with a
  price sensor that changes within the hour the mean price of the hour is used. Home Assistant does not say if a sensor was away for
  a part of the hour.
- **Holiday mode and extra consumption** in the past are left out of the usual days as far back as BattMind remembers them.
- If the statistics, the buy prices or the unit of a sensor can't be read, it tries again after the next hours, up to 24 times, and
  again after a restart. If only the sell prices are missing their tariffs, it makes the days it can at once and the hours that sold
  later. While the first price source with a recorded price for an hour is not ready, the hour waits for it: another source's price is
  not used instead.
- After you restore a backup the bills of the days since the backup are made from the statistics. The days in the backup keep their
  figures, and the other sections of the analysis do not get the days that are missing.

How well it hits, tested backwards on 250 made up months (prices and use that swing from day to day; the mean error in % of the
month's turnover):

| Calculated on | 1st | 5th | 10th | 15th | 20th | 25th | 28th |
|---|---:|---:|---:|---:|---:|---:|---:|
| Without solar panels | 19 | 17 | 14 | 11 | 7 | 3 | 1 |
| With solar panels | 45 | 35 | 24 | 19 | 12 | 6 | 3 |

With solar panels the bill is a small difference between large amounts, and the weather decides it, so look at the range early in the month.

Other attributes: `month`, `so_far`, `planned`, `estimated`, `fixed`, `average_price` (per bought kWh so far), `days_known`,
`days_planned`, `days_estimated`, `days_missing` (the part of the estimated days that is over), `usual_days` and `days_without_sell_price` (whole days that only lack a sell price).

### Economy per month

From the charging history:

| Column | Meaning |
|---|---|
| Charged (☀️) | kWh into the battery, in brackets the part from solar |
| Charge price | what a kWh in the battery cost: grid at the buy price less the *Refund*, solar at the sell price it would otherwise have earned |
| Discharged | kWh out of the battery |
| Value | what a discharged kWh was worth: the energy the house didn't buy, plus sales |
| Margin/kWh | value minus charge price – the margin per kWh before loss and wear. The bigger, the better the battery moves energy from cheap to expensive hours |
| Avg. price | the month's average buy price less the *Refund*, over all hours |
| Savings | what the battery saved, after loss and wear |

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/economy-per-month.png" alt="Economy per month" width="760"></p>

</details>

### Per rule (12 months)

Charged and discharged kWh per rule. For charging, **est. gain** is the charged kWh after loss, valued
like the battery's discharges on average, minus their price and wear. For discharging, it is the actual
savings. Both tables show the same money from two sides – don't add them up.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/per-rule-12-months.png" alt="Charged and discharged kWh per rule over 12 months" width="380"></p>

</details>

### Hindsight score

How much of the possible saving was reached each day:

`score = saved ÷ possible`

- **Possible** is what the battery could have saved that day: the cost without the battery minus the best
  possible cost, for a battery that ends the day at the level it started.
- **Saved** is possible minus what the plan lost: the actual cost minus the best possible cost for a plan that
  nets the same battery energy as the day did (by the efficiency model; the measured end level is only a check
  that the day's energy adds up).

So energy left in the battery for tomorrow, or taken from what was charged yesterday, is neither a gain nor a
loss, and a plan that is the best possible one scores 100 % whatever level the day ends at. A score is **never over
100 %**: *Saved* is never more than *Possible*, also when a day did something the best possible plan may not do (for
example a sale from the reserve for the house) and cost less than it.

The best possible plan keeps to the battery's **minimum and maximum level** from the setup. When the battery was
measured outside them (for example the sun filled it above BattMind's maximum), the best possible plan may that day
reach as far as what was measured, within 0-100 %, so the day is still scored. It never sells from
the **reserve for the house** (the house may use that energy, like in BattMind's own plan; the reserve counts as it
is set when the day is calculated, without the switch *Larger reserve when the forecast is often off*, so the score shows what that safety cost). Within that range it may charge and discharge as often as it pays, so it can
move more than the range holds in a day.

The best possible cost is calculated afterwards with the day's actual consumption, solar and prices, the same
power limits, wear and profit requirements (*min. profit per kWh*, *min. total profit*, *min. kWh to sell*), and
the efficiency at each charge/discharge power (when the efficiency curves are used). An hour whose price changes
within it is calculated **price interval by price interval**: what happened in each interval at its price, with
the power limits of the interval and the hourly minimums split over its intervals. A trade that would not
have met the requirements is not counted as a possible saving. Big moves are whole steps of about 0.05 kWh of
battery level (up to 0.2 kWh for the biggest batteries); in every hour the best plan can also cover the whole house load or store the whole solar surplus
exactly, so a small load or surplus is neither lost nor invented. Forecast errors still count against the score –
100 % would require knowing the future. A day whose possible saving is no more than the rounding of
the model (a few level steps at the day's highest price) shows – instead of a score; the 30 day figure still
adds those days' saved and possible amounts.

What is left out of the score:

- **Ignored consumers and Cable Juice Planner chargers** (also a charger on its own meter). What they took from
  the solar surplus and then from the battery is taken out of the day's solar and discharge, so the battery
  charging a car is not counted as a sale to the grid, and the best possible plan is not asked to keep that
  energy either.
- **The battery's standby consumption** and the efficiency model's own error. Many batteries use tens of watts
  around the clock. What the power sensor doesn't show (only the level falls) is left out because the best possible
  plan has to net the same battery energy as the day did, by the same efficiencies, so a battery that lost 1 kWh
  that way is not blamed for it. What the sensor does show of a **resting battery** is taken out of the day: charging
  and discharging both under 0.1 kW, without a solar surplus, and discharging no more than half of what the house
  needed. That is a small trickle from the grid into an empty battery, or a few watts out of a held one. A small
  flow with a purpose stays: charging from a solar surplus, or covering a small house. The other figures of the day
  still show what was measured.

Only days that can be trusted are scored. A day has no score when an hour was not recorded, the house
consumption or battery power sensor was lost for a large part of an hour, the buy or sell price of an hour is not
a real price (a forecast, an estimate from the price history or an offline price), the battery level at the start or end was
not measured (never the 100 % fail-safe), the day's energy does not add up (more than 30 % of the usable battery
off, for example a jump of the level, or an ignored consumer took more battery energy than the battery has room
to refill), the battery cannot be modelled, the hours were recorded by an older version, or it is the day the
clocks go back (25 hours). An hour counts only when every one of its price periods has a real price. An hour
without sensor readings for each period is calculated as one, at the mean of its prices. The battery level is read from the
sensor itself, never held over from before it was lost. Days from the long-term statistics have no
hourly prices and are not scored. The table and the calendar show every day of the last 30 that has a score; the table lists the 15 newest and folds the older ones under *Older days*. Below the table the dashboard lists the days of the last 30 without a score and
why.

When the calculation of the score changes, a day scored by an older version keeps its stored figures: it is shown
in the table with 🔄, by the formula of that version. Those days cannot be compared with the newer ones, so they
are not part of the 30 day figure, and they are not listed as days without a score. A day whose hours were
recorded by an older version and that has no stored score is still listed as one.

#### The Reason column

The last column says what happened in the hours where the day lost most against the best possible plan:

| Shown | What happened in the hour |
|---|---|
| ✅ Optimal | the day reached 100 % (before rounding) |
| ✅ Nearly optimal | the day reached 90 % or more; at most one reason is added below it |
| ⏸ Held | the best plan used the battery more, and BattMind held it for at least 10 minutes |
| 🔌 Little grid charging | the best plan charged, and grid charging was asked for less than 15 minutes of the hour |
| ⚠️ Battery did not follow | grid charging or selling was asked for at least 45 minutes, and the plan check found that the battery did not do it |
| ▶️ Used early | the battery gave energy the best plan kept for later |
| 💰 Sold early | the battery sold energy the best plan kept |

An hour's loss is what the day's choice in it cost: from where the day had left the battery when the hour started, with
the rest of the day after it done as well as possible. So the losses of the hours add up to what the day lost (an hour
the calculation has no figure for is left out). Only an hour that lost at least 0.10 DKK (converted
for another currency) is named, at most two a day and at most one on a day of 90 % or more. An hour without a sure
reason is not named; the next dearest one may be. Nothing the battery could not do is named: no hold of an empty battery, no missing grid charge for a full one, in an
hour with a solar surplus or when grid charging is not one of the battery's actions, and *did not follow* only where the
plan check judged the same hour so. – means there is no reason: also while it is being calculated (during the next day,
a little every hour, so no single run holds up planning for long), for a day from before BattMind recorded the actions of
each hour, or when Home Assistant was off for so long that the calculation was not finished. The column says **what**
happened, not always **why** BattMind chose it: a forecast that was wrong and a choice that was bad look the same.

A day that starts with a full battery and has no cheap hour left to charge in has little possible saving of its
own: its use of yesterday's energy is not counted as a saving that day. The score of a single day can therefore
jump; the 30 day figure adds saved and possible over all days.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/hindsight-score.png" alt="Hindsight score per day" width="380"></p>

</details>

### Solar panels and battery together

Only with a solar production sensor. What the house paid the grid per month in three cases, from the hours BattMind
recorded with real prices (a bought kWh at the buy price, a sold one at the sell price, per price interval):

| Column | Meaning |
|---|---|
| Without solar and battery | the use of the house bought from the grid (the house meter without the ignored consumers, for example a car) |
| Solar only | the same house with its solar panels and no battery: the sun covers the consumption first, the surplus is sold |
| Solar and battery | what the grid bill really was, with the battery charging and discharging |
| Solar saves | without solar and battery − solar only |
| Battery saves | solar only − solar and battery: in cash, with loss but **without wear** |
| Saved in total | without solar and battery − solar and battery |

The bottom row, **Total**, adds up each column for the months shown (at most 13). It is marked \* or ≈ when one of the months is.

**Battery saves** is cash and not the same figure as **Savings** in *Economy per month*, which values the energy by what it cost
in the battery and is after loss and wear. A month marked \* is only a part of the month: days from before this was counted, and
hours that were never recorded, and hours without a real price or with a lost house or battery sensor, are left out, never counted
as 0 (the three bills of such a month are therefore lower than the real ones). An ignored consumer and a charger on its own meter take what the house leaves of the solar surplus and then of the battery
(as in the score), so that energy is no saving of the sun or the battery. The first month, and a month that BattMind was
taken into use in the middle of, is always a part of a month, and so is a month with a 25-hour day (the repeated hour is one hour). A month whose hours were not recorded with prices (read from the long-term statistics, or recorded before these figures existed) is
estimated and shown with a ≈ in front (`savings_estimated`, also `savings_estimated` in `total`): the use of the month without the
ignored consumers at the month's average buy price, the sun's own use in the house (the production less the surplus) at the same
price, without sales, and the battery's savings plus the wear of what it discharged. It is an approximation, not a bound: the mean
price is not weighted by the use. The sensor `sensor.<prefix>_analysis` holds the figures per month (`bill_without_all`,
`bill_solar_only`, `bill_actual`, `saved_solar`, `saved_battery`, `saved_total`, `savings_partial`) and their sums in `total`
(the three bills and the three savings); a month without them has none (`null`), not 0.

### Savings against plain self-use

An **estimate** of what BattMind saved compared with plain self-use, the control most inverters have themselves: the solar surplus
goes into the battery, the battery covers the house, nothing is charged from the grid and nothing is sold from the battery on
purpose. The section is shown with and without solar panels.

After each day the day is replayed that way, on the same rows as the [hindsight score](#hindsight-score): the measured consumption,
sun and battery, the real prices per price interval, and BattMind's battery with its size, minimum and maximum level, power, losses
and wear. Surplus that does not fit is sold at the sell price (which can be negative); what the battery cannot cover is bought.

*Saved = plain self-use − as it was + energy left*

| Column | Meaning |
|---|---|
| Plain self-use | the grid bill of the house plus the battery's wear, replayed |
| As it was | the same for the day as it was (the `actual` of the score) |
| Energy left | the change during the day in the value of the energy the real battery has more (or less) than the replayed one |
| Saved (estimate) | the sum. Negative when BattMind did worse than plain self-use: it is shown and counted as it is |

**Example.** A battery of 10 kWh, used between 1 and 9 kWh, with 10 % loss each way and a wear of 0.10 per charged kWh. It starts at
1 kWh. BattMind buys 3 kWh at 1.00 in the night, stores 2 kWh of sun and covers 3 kWh of house in the evening at 3.00. It cost
3 × 1.00 + 5 × 0.10 = **3.50**. Plain self-use only has the sun: 2 kWh give 1.62 kWh in the evening, and the other 1.38 kWh are
bought: 1.38 × 3.00 + 2 × 0.10 = **4.34**. BattMind also ends the day with 1.17 kWh more in the battery. At the day's average buy
price of 2.04 less 10 % they are worth **2.14**. Saved: 4.34 − 3.50 + 2.14 = **2.98**.

**The energy left.** The replayed battery is not set equal to the real one every morning. The difference is carried to the next day and
used there, so energy bought tonight for tomorrow shows its real gain tomorrow. What is added to the difference is valued at the
day's average buy price less the discharging loss, and what remains of it keeps its value when the prices change. Over **days in
a row** the errors in the values cancel out: only the value of the last difference is an estimate, at most one battery's content.
After a day that was left out both batteries start equal again, because what happened in between is not known. The value of the
difference before the break is then never settled against what the energy really saved, so **each left-out day leaves one estimate in
the sum** (days left out in a row leave one together). A month with many days left out is therefore less certain than its number
of counted days suggests.

**Counted in**, also when it costs money on purpose: storm warnings, the battery level target, quiet hours, hours you have chosen, a full charge, extra consumption,
holidays, and the time the battery was controlled by hand. The figure is what the battery really did.

**Days left out** are never 0. They are counted per month, and the line under the table gives the reasons for the last 30 days:
an hour that was not recorded (also the 25-hour day), a lost sensor (the solar sensor too, in the middle of the day, but not in
the polar night, where there is no sun to miss), no real
price, no measured battery level, energy that did not add up (for example a calibration), and

- *sun may have been cut*: the export was stopped or is limited, the real battery could take no more and the replayed one still
  had room. How much sun plain self-use would have stored is not known then. When the replayed battery had no room the day counts, and
  the replay is given the same stop or limit: what it would export beyond the measured export counts as cut and costs nothing at a
  negative sell price. What the export stop itself saved is therefore not in the figure. An ignored
  consumer that took the sun (a car at midday) does not show that nothing was cut, because it may have run for only a part of the hour:
  with a stop or a limit such a day is left out too when the replayed battery had room.
- *several BattMind batteries on the same house*: the consumption cannot be shared between them.

A day from before this figure existed is left out too.

**How wrong it can be**

- The inverter's own mode may have another minimum level or power, or behave in another way. BattMind cannot know it.
- The consumption and sun are sums per hour (or price interval). In a simulation of batteries that ran plain self-use themselves,
  where the figure should be 0, a month was within about 0.1 % of what the house's consumption costs without a battery, and 95 % of the
  days within 0.5 %. Short peaks above the battery's power are not seen: the replay covers them, which makes the saving too low.
  With about an hour a day of 4 kW peaks and a 3 kW battery it was 1–2 % of that cost too low over a month.
- Ignored consumers and chargers on their own meter are left out, as in the score. An inverter would often have covered them from
  the battery too.
- In an hour (or price interval) with both charging and discharging, no more charged than the sun gave counts as passing clouds, and the
  replay gets the same loss and wear. If it was really charged from the grid, the saving is a little too high.
- With an export stop or limit, an hour in which the house used more than the sun gave counts as an hour without cut sun. If the house
  used it in a short peak, sun may have been cut in the rest of the hour, and the saving is then too high.
- The replayed battery loses the same standby energy as the real one, but not while it is empty. The saving is then too low by at
  most the standby use of those hours.

The sensor `sensor.<prefix>_analysis` has the last 30 days in `self_use` (`date`, `saved`, `cost`, `actual`) and the reasons in
`self_use_missing`. Each month, and `total`, has `saved_self_use`, `self_use_days` and `self_use_missing`; a month without a day that
counts has `null` in `saved_self_use`, not 0.

### Cycles and wear

One cycle = discharged kWh equal to the battery size. **Wear** = wear per kWh × charged kWh. Use it to
check the wear you set against the battery's guarantee (e.g. 6000 cycles).

Under the monthly savings chart a **calendar** shows the saved value of the hindsight score for the last 30 days:
one square per day, a column per week with Monday first, the total and the best day below. Days scored by an older
model are faded and are not counted in the total or the best day.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/cycles-and-wear.png" alt="Cycles, wear and savings per month" width="760"></p>

</details>

### Self-sufficiency

Where the house's consumption came from per hour: first solar, then the battery, the rest from the grid.
**Self-sufficiency** = (solar + battery) ÷ consumption. **Export** is solar and battery energy sold.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/self-sufficiency.png" alt="Self-sufficiency per month" width="760"></p>

</details>

### Planned against actual

Every evening at 23 BattMind saves what the plan wants to charge from the grid and sell the next day, and
compares it with what happened. Big differences come from forecast errors, and from plans that change
during the day when prices or the battery level change.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/planned-against-actual.png" alt="Planned grid charging and sale against actual" width="760"></p>

</details>

### Empty in the expensive hours

Days where the battery was empty (at most 2 % above the min. level) in one of the day's 4 most expensive
hours, and the kWh and money bought from the grid in them. Many such days suggest:
- the battery is too small for the evening, or
- the consumption forecast is too low (see **Forecast accuracy**), or
- the profit requirements are so high that BattMind doesn't charge.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/empty-in-expensive-hours.png" alt="Days with an empty battery in the most expensive hours" width="380"></p>

</details>

### Forecast accuracy

The average error per hour between the consumption the plan expected and the measured one, for each
forecast type. ✅ marks the type the plan uses, ⭐ the most accurate the last 30 days. Each hour is predicted from the
same weekday once the history has at least 4 measurements of that hour on that weekday, until then from every day (see
[Consumption forecast](how-it-works.md#consumption-forecast)), so the live columns judge the forecast the plan really used; the pure columns (below) replay the same rule on the stored history.

The line 🎚️ **Correction factor now** above the table is the number the plan multiplies the consumption forecast by: the
measured consumption of the last 48 hours divided by the forecast for the same hours. 1.00 is no correction, 1.10 means the
house used 10 % more than expected. It is kept between 0.5 and 3.0 and is recalculated with the plan, so it can change
during the day. The attribute is `hour_cost_prediction_correction_factor` of `sensor.<prefix>_powerwall_action`.

| Column | Meaning |
|---|---|
| Avg. kWh/hour | what each type expected per hour on average over 30 days. The 📏 **Actual** row at the top is the measured consumption |
| Error 7 / 30 days | the average error per hour in kWh |
| Relative | the error as a share of the consumption |
| Bias | > 0: the plan expected too much on average |
| MAE (pure) | the mean absolute error of the pure forecast in kWh per hour (see below) |
| RMSE (pure) | the root mean square error of the pure forecast in kWh per hour; never below the MAE (pure) of the same row, and it weighs big misses more |
| Skill (yesterday / last week) | 1 minus the MAE (pure) of the forecast divided by the MAE (pure) of the naive forecast on the same hours: 0 % is as good as the naive one, 100 % is perfect, below 0 % is worse; empty below 30 hours or when the naive MAE is 0 |
| Naive rows | the same hour yesterday and the same weekday last week, measured on the same hours as the pure forecast; the reference of the skill |

The error is counted hour by hour, so a type can hit the average and still miss a lot in the single
hours: the type closest to the actual average is not always ⭐. When another type is more accurate, a
warning shows the numbers behind the suggestion: both types' error, how much smaller it is, and what
each expected against the actual consumption. Choose the type under *Settings → Forecast type*.

Which type is best can change over time (e.g. into winter). With **Choose the forecast type automatically**
on (on by default; the switch is in this section and under *Settings → Forecasts*), the plan uses the type
with the smallest error the last 30 days instead:

- it starts after 7 days of measurements; until then the selected type is used
- it starts at the selected type and only switches when another type has at least 5 % less error, so it
  does not swap back and forth between nearly equal types
- an info line under the table shows the type in use, or how many days it is still waiting for

Below it the same error **by weekday**, the last 8 weeks: a table with a row per weekday (the days with a recorded
forecast, the actual consumption per hour and each type's error, ⭐ the most accurate type on that weekday) and a chart
with a column per type and weekday, Monday first (its dashed average line is the average of the first type shown: EMA
unless it is hidden). It shows whether e.g. Saturdays are hit worse than weekdays. It is also shown when the last 30
days have no recorded forecast. Days recorded before the forecast read the same weekday were judged against the
forecast from every day, so for up to 8 weeks after that update the figures mix both.

**Pure forecast (MAE, RMSE and skill).** The live columns (error 7 / 30 days, bias) measure the forecast the plan uses. That
forecast is multiplied by the correction factor of the last 48 hours. The factor is measured on the 48 hours before the hour
being forecast, so the measured hour is never part of its own correction: the live figures are out of sample. They differ
from the pure figures in three ways: the correction factor, the window (7 and 30 days against all measured days with at least 7 earlier days) and the
depth of history each forecast had.

The MAE, RMSE and skill columns measure the **pure forecast**: the same forecast without the correction factor. BattMind
replays it once a day on the stored consumption history, over the days the history keeps (56 by default). Each hour is
predicted from the earlier days only: from the same weekday once there are 4 such days, else from every day. Two limits follow:

- A target with fewer than 28 earlier days usually has fewer than 4 days of its own weekday, so it is predicted from every
  day. For 56 kept days these are the first 21 of the 49 target days, so the pure figures mix both rules, while the plan with
  its full history uses the weekday rule.
- The measurement covers the targets with at least 7 earlier days (7 to 55 earlier rows for 56 kept days), not all 56.

An hour counts only when both naive rows exist for it (the same hour yesterday and the same weekday last week). The skill
compares the pure MAE with that of the two naive forecasts on the same hours; it is shown from 30 hours and only when the naive
MAE is not zero. The figures are kWh per hour and for information only: they do not change the forecast type the plan uses,
nor the automatic choice. A figure based on few target days is noisy; compare it with the hours shown in the note under the table.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/forecast-accuracy.png" alt="Forecast accuracy of the consumption forecast types" width="760"></p>

</details>

### Consumption forecast

The predicted consumption per hour for the forecast period with the three forecast types, and the accumulated
consumption. Each hour is predicted from the same weekday once the history has at least 4 measurements of that hour on
that weekday, until then from every day, so a Saturday can look different from a Monday. The selected forecast type is
used in the plan; [Forecast accuracy](#forecast-accuracy) shows which one is most accurate. The grey dashed line is the
selected type made from every day (not the same weekday), with its own correction by the last 48 hours: it is only
shown for comparison, the plan does not use it.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/consumption-forecast.png" alt="Consumption forecast per hour with the three forecast types" width="760"></p>

</details>

#### Base load

Below the chart is what the house uses all the time, measured at night, and what it costs per day, month and year. It is an estimate:

- Each of the last 14 nights gives the mean of its 3 lowest hours between 0 and 6 o'clock, and the figure is the median of the nights,
  so a single night with guests or a dishwasher does not move it. At least 5 nights are needed.
- It is made from the consumption the forecast learns from: without the battery's charging and without the consumers you have chosen
  to ignore. BattMind can't tell a car, a heat pump or a flexible load apart from the house when it is not on that list, so it
  counts when it runs all night.
- Hours are left out when the meter had no number or [stood still](how-it-works.md#a-consumption-sensor-that-stands-still), in the
  [holiday mode](how-it-works.md#holiday-mode), and when more than 500 W of battery charging and ignored consumers had to be taken off
  the meter: two sensors that differ by a few percent would leave an error as large as the base load. With a battery that charges
  from the grid most of every night the figure can therefore stay unknown. A meter that is steady on most nights is taken as a coarse
  one and not a stuck one, so its nights count.
- The cost is the mean buy price of the last 30 days (at least 168 hours with a price) for every kWh, as if all of it was bought from
  the grid. Sun and battery make it lower in reality.

With too little data the card says so, and no figure is shown. The plan does not use the base load. The numbers are in the attribute
`base_load` of `sensor.battmind_analysis`.

### Solar forecast

The solar surplus the plan expected for the next day (saved the evening before) against the measured
surplus: **Plan** is the combined forecast, without the deduction of
[Be cautious with the solar forecast](how-it-works.md#be-cautious-with-the-solar-forecast) when that switch is on (the page measures how good
the forecast is, not how cautious the plan was), **History (weather)** the part from the stored solar history,
**Forecast integration** the solar forecast integration you selected (Solcast, Forecast.Solar or Helios Forecast).
**Bias** > 0: too much sun was expected.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/solar-forecast.png" alt="Planned against measured solar surplus per day" width="760"></p>

</details>

### Price forecast

How well the price integration's forecast (e.g. Carnot in Energi Data Service, or Strømligning) hit the
real buy price. Every hour BattMind saves the forecast for the coming days, without its own small adder
per day ahead. When the real prices of a day are published (around 13:00 the day before), they are compared
with what the forecast said 1, 2, 3 … days before.

| Column | Meaning |
|---|---|
| Days ahead | how many days before the forecast was made. 1 = the day before, before the real prices came |
| Days | days compared the last 30 days |
| Error 7 / 30 days | the average error per hour in kr/kWh |
| Bias | > 0: the forecast was too high on average |
| Worst hour | the biggest error in a single hour |
| Cheapest found | how many of the day's 4 cheapest hours by the forecast really were among the 4 cheapest – the hours the plan charges in. In brackets the extra price per kWh of picking them by the forecast |
| Most expensive found | the same for the 4 most expensive hours – the hours the plan uses the battery in |
| Correction | what the plan adds to the forecast prices for that day ahead: minus the bias, after 7 days of measurements and at most ±0.50 kr. (converted for another currency, see [how it works](how-it-works.md)) – while there are too few days, or when *Correct the price forecast* (*Settings → Forecasts*) is off |

The level of the forecast matters less than the order of the hours: a forecast that is 0.30 kr too high
but finds the right cheap and expensive hours plans almost as well as the real prices. The charts show the
real price against the forecast 1 to 7 days before per hour (from 2 days ago to 4 days ahead), the
corrected forecast the plan uses for the coming hours, and the error per day for the last 31 days.

The measurements always use the forecast as the price integration published it, never the corrected one,
so the correction does not measure itself.

Only the buy price is measured, and only hours with a forecast from the price integration. Hours BattMind
fills from its own price history are not included. The first numbers come at 13:00 the day after the first
start, "3 days ahead" after 3 days.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/price-forecast.png" alt="The price forecast against the real price per day ahead" width="760"></p>

</details>

### Measured round trip loss

`1 − discharged ÷ (charged − change of the battery level ÷ charging efficiency)`, measured with the
battery's power sensor (AC to AC), per month, the last 30 days and in total. The change of the battery level
is counted as the AC energy it took to charge it, so a day that empties the battery does not look too lossy
and a day that fills it does not look too efficient.

The loss is added up from whole days that charged at least 20 % of the battery size. With at least 10 such
days, a day whose loss is more than 3 scaled median absolute deviations from the median of all days is left
out as an outlier – typically a jump of the battery level (recalibration) or a day the battery hardly ran,
where its standby consumption dominates. The month table shows how many days were left out (**Outliers**).

The power sensor should measure on the AC side, between the inverter and the house. A sensor on the battery
(DC) side does not see the inverter's conversion, so the measured loss is too low.

**Used now** is the loss BattMind plans with: the configured one, or, if *loss from history* is on, the measured
one of this page (the total of all recorded days) once the days it counts have charged 6 full cycles. The configured
one is also used while the loss can't be measured: without enough such days, or when more came out of the battery
than went in. When efficiency curves are configured, **Used now** is their combined loss at the configured maximum
charge/discharge power.

If the measured loss is far from the configured one, check the battery power sensor (and its sign) before
changing the loss.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/measured-round-trip-loss.png" alt="Measured round trip loss per month against the configured loss" width="760"></p>

</details>

### Battery efficiency

BattMind measures the charging and discharging efficiency at each AC power itself. Every hour it goes
through the battery power and battery level since the last time: between two changes of the battery
level the battery moved exactly the difference of the two levels, so the AC energy of the power sensor
in that time is compared with it (charging: battery kWh ÷ AC kWh, discharging: AC kWh ÷ battery kWh).
A measurement covers at least 1 % battery level and 2 minutes; it is skipped when the battery was idle
for more than 10 % of the time, ran the other way for more than 3 % of the energy, or the power sensor
was unavailable. The measurements are added up per 500 W step of AC power; consecutive measurements in
the same step share their boundaries, so the rounding of the battery level cancels out. A step is used
once it has at least 20 measurements and 2 kWh (efficiencies above 100 % are capped at 100 %, below
50 % are not used). Beyond 100 kWh in a step the older measurements count half, so the curve follows
an ageing battery.

The first time, BattMind reads the battery power and level from the Home Assistant recorder history
(up to 30 days, as far as the recorder keeps it; one day at a time in the background), so the curve
does not have to wait for new data. Only the history before the hourly measuring started is added,
so nothing is counted twice. BattMind's own charging history cannot be used for this: it stores the
energy per hour, and its battery percentages are calculated from that energy, not measured. The
long-term statistics only have hourly means, which cannot show when the battery level changed.

The solid lines are the curves BattMind plans with: a configured curve, otherwise the measured one. The
dashed lines show every measured step, including the ones without enough measurements yet. The table
below says per direction which curve is used, how many steps are in use and how much energy has been
measured. Without a curve the round-trip loss is used.

The power axis ends at the highest power the battery may charge or discharge with (*Max charging power* and
*Max discharging power*), or at the highest measured step if that is higher (`efficiency_curves.max_power` in the
`analysis` attribute of `sensor.battmind_analysis`). A configured curve point above that is outside the chart, and so is the marker of the
current power when the battery runs above it (a *Max charging power* or *Max discharging power* set lower than the
battery really runs).

The configured battery size converts the battery level to kWh. If it is wrong, the charging and
discharging efficiency move in opposite directions; their product, the round trip, stays right.

BattMind interpolates linearly between the points and uses the nearest endpoint outside the range, just
as the whole-period optimiser does. **Enhance battery efficiency** under **Settings → Battery** decides
whether the curves are used in calculations. Turning it off keeps the graph, the saved curves and the
measurements, but planning uses the round-trip loss.

#### Charging power by battery level

A battery charges more slowly when it is nearly full, so the full *Max. charging power* is not reached all the way
to 100 %. BattMind measures this from the same data as the efficiency: every measurement also gives the average AC
power at a battery level, kept per band of 10 % (`efficiency_curves.taper` in the `analysis` attribute of
`sensor.battmind_analysis`: the bands, the power, the number of measurements and days, and the caps in use).

- **Careful on purpose.** Only measurements from hours that proved a grid charge count (the plan asked for it for at
  least 3/4 of the hour and the battery took more than the sun could have given, see the plan check): there the battery
  sets the power. A charge by the sun is as slow as the sun is, and would teach a taper that is not there.
  A band's power is the 90th percentile of its measurements, and it needs at least 6 measurements from 3 different
  days. A cap is only learned when the battery clearly charged faster in another band (below 90 % of the best
  band's power): a battery that is only ever charged slowly keeps the rate you set. A cap is never above that rate.
- **How it is used.** An hour is walked through the bands: the battery charges at the power of the band its
  level is in, so an hour that starts at 85 % takes less than one that starts at 50 %. The optimisation plans within
  that from the start, the level forecast and the solar charging use it, and the rules' charge hours that ask more
  than the battery takes are cut to it (the reason of the charge says so). The plan that blocks solar charging to sell
  the sun does not count on the sun refilling the battery faster than the slowest band takes. Nothing changes without
  measurements.
- **It takes a few days.** The history of Home Assistant's recorder has no plan to tell grid charges from solar
  charges, so it is not read: the taper is learned from the grid charges BattMind plans from now on. A cap stays until
  newer measurements replace it (the newest 200 of each band are kept).
- **Where the plan is cut.** The rules' charge hours are cut to what the battery takes; a sale that was paired with a
  charge that was cut keeps its planned kWh until the next plan (it is made again every interval from the real level).
- **Settings → Battery → Learn charging power by battery level** decides whether the plan counts on it. The
  measuring goes on when it is off. The [what-if simulator](what-if-simulator.md) does not use it.

#### Discharging power at a low battery level

Many batteries discharge more slowly when they are nearly empty, so the full *Max. discharging power* is not reached all
the way down to the minimum level. BattMind measures this from the same data, per band of 10 %
(`efficiency_curves.discharge_taper` in the `analysis` attribute of `sensor.battmind_analysis`: the bands, the power, the
number of measurements and days, and the caps in use, each marked `estimated` or not).

- **Careful on purpose.** Only measurements from hours that proved a forced discharge count (the plan asked for it for at
  least 3/4 of the hour and the battery gave more than the house used, see the plan check): there the battery sets the
  power. In a normal hour it gives what the house uses, and that would teach a limit that is not there.
- **Slow and steady.** Each day gives a band one value (the 90th percentile of that day's measurements, so one sale that
  was limited does not count), and the power of a band is a moving average of its days that follows the newest ones; a
  day with fewer than 3 measurements in the band weighs less (one stray measurement is not a day). A band needs at least
  6 measurements from 3 different days. A cap is only learned when the battery clearly discharged
  faster in another band (below 90 % of the best band's power): an export limit or an inverter limit lowers every band
  alike and is never taken for a taper. A cap is never above the power you set.
- **Estimated below the levels with enough measurements.** When at least two bands with enough measurements are slower, and slower the lower they are,
  the bands below the lowest one with enough measurements get an estimate from that trend (*estimated*): never faster than the band
  above, never above the power you set and never below a tenth of it. A band's own measurements replace the estimate
  as soon as it has enough.
- **How it is used.** An hour is walked down through the bands: the battery gives the power of the band its level is
  in, so a sale or a house hour that starts at 25 % gives less than one that starts at 60 %. The optimisation plans
  within that (the house hours too), and the rules' sales and the level forecast of the sale hours use the same
  figure. *Buy to sell* sizes each sell period on what the battery gives in that period from the level its own charge
  brings it to (a quarter from 28 % gives a quarter of the 20–30 % band's power), so a sale from a low level is not
  left under *min. kWh for export*; the hour as a whole is still held to what the battery gives, as below. A rule
  sizes a sale on the level forecast of when it planned it, and a sale planned after it in an earlier hour lowers that
  level: the rules' sale hours that sell more than the battery gives at the level it then has are cut to it, and no
  sell period sells more than its share of what the battery gives in the hour (the reason of the sale says so). A sell
  period left under *min. kWh for export* is not sold and does what the rest of its hour does; an hour with no sale
  left supplies the house. *Min. total profit* is not checked again (the profit per kWh is the same), except for a
  *Buy to sell* sale, which is dropped when what is left of it earns less. A charge that *Buy to sell* bought for the
  sale is cut with it, by what is no longer sold (at the loss of a round trip; the reason of the charge says so);
  hours held for the sale stay planned. It is one pass: the smaller charge starts the sale a little lower again, which
  the next plan, made from the real level, takes into account. Nothing changes without measurements.
- **Settings → Battery → Learn discharging power at low battery level** decides whether the plan counts on it. The
  measuring goes on when it is off. The [what-if simulator](what-if-simulator.md) does not use it.

The graph *Power by battery level* shows both: the x axis is the battery level (each point is the middle of its band),
the y axis kW. The dashed lines are the measured power of every band (also bands without enough measurements yet;
discharging: a day with a single measurement in a band does not count), the
solid lines the caps the plan counts on (only with the switches on; the discharging caps include the estimated ones).
The table below it counts per direction the measured bands, how many of them are judged, and the bands the plan
limits (how many of them are estimated, or *off* when the switch is off).

#### Measured capacity

Below the efficiency table, **Measured capacity** shows what the battery's power sensor saw per 100 % of battery level,
next to the configured battery size (`battery_capacity` in the `analysis` attribute of `sensor.battmind_analysis`). It is
always measured. Whether the plan counts on it is decided by a switch (below); the efficiency curves, the taper and the
measuring itself always use the configured size.

- **Two bounds, not one number.** The power sensor gives the energy that went through it, and the efficiency is not known
  exactly. Per 100 % of level, the energy that went in while charging is the capacity ÷ the charging efficiency, so it is
  an *upper* bound of the usable capacity (the inverter's own use pushes it up too). The energy that came out while
  discharging is the capacity × the discharging efficiency, so it is a *lower* bound. They are never blended. Their
  ratio, discharging ÷ charging, is the round trip of the runs; it is not the same figure as the measured loss above,
  which comes from whole days and includes what the battery uses while idle.
- **What counts.** A run is an unbroken stretch of the same measurements as the efficiency (see above) in one direction
  that covers at least 40 points of battery level. Both ends are the times the level changed, so the rounding of the
  level is the same at both ends and cancels. A run ends when a measurement is skipped, the direction changes, there is a
  gap, or the level jumps by more than 10 points in one step (a calibration of the battery; the jump itself is in no
  run). A run without a new measurement for 2 hours is closed. A bound is shown from 3 runs per direction (the median;
  the newest 20 are kept). BattMind measures what its recorded buffers of the battery power and level hold (the last 50
  hours, filled from the recorder when the integration starts); the longer recorder history that the efficiency reads the
  first time is not used for this. Another power sensor, level sensor or sign starts the measuring again.
- **What it says.** It only suggests, because it assumes that the battery level follows the energy in the battery evenly
  (a battery management system that recalibrates, or a battery whose level is not linear, moves the figures) and the
  measurements allow a little energy the other way and idle time. If a charging bound is more than 5 % below the
  configured capacity, the usable capacity looks smaller than configured (*smaller than configured*); if a discharging
  bound is more than 5 % above it, it looks larger (*larger than configured*). If more energy comes out than goes in
  per point, that points to a measurement problem: the sensor may measure the two directions differently, or the level does not follow
  the energy evenly (*check the sensor*). Otherwise the measurements do not contradict the configured capacity.
- **Settings → Battery → Use measured battery capacity** (on by default; the switch is also above the table) decides
  whether the plan counts on the measured capacity. On, and only when the measurements say *smaller than configured* (the
  charging bound is more than 5 % below the configured capacity, with runs in both directions: at least 3 each), the plan
  uses the charging bound rounded down to 0.1 kWh instead of the configured battery size: for the conversion between
  battery level and kWh, the optimiser, the rules, the storm floor, the cost of what the battery holds, the measured loss
  and the cycles. It is never more than the configured size, and a bound under half of it is not believed (then the
  configured size is used, and **Used now** says *configured*). **Used now** shows what the plan counts on and why:
  *configured* (the switch is off, the measurements do not say smaller, or the bound is not believed), *measured*, or
  *configured: a measured efficiency curve is in use*. In that last case the configured size stays: the measured curve was
  measured with it, so it already follows the battery in the energy the plan converts, and changing the size as well
  would correct twice (a charging curve is capped at 100 %, so what the capped part would have corrected is not
  corrected: the plan then keeps more loss than measured, never less). With configured curves or the fixed round-trip
  loss the size is the only thing that can follow the measurements. The size is part of what makes the plan replan, and
  the card follows it after the next plan. The [what-if simulator](what-if-simulator.md) uses the configured (or
  scenario) size, and the hindsight score the size the plan counted on when the day was scored.
- **Limits.** The measurements give a bound, not the capacity, and assume that the level follows the energy evenly. The
  charging bound is an upper limit of what the battery holds, so the plan is nearer the runs than with the configured
  size and normally still not past them; with a very good configured efficiency (about 98 % or better) or a discharging
  efficiency below the measured round trip it can land a little on the pessimistic side (more loss than measured). The
  charging history keeps the energy in kWh and the level it is worth is calculated from it with the size in use, so the
  cost and the age of the energy in the battery follow a change of the size at once. A changed configured battery size,
  power sensor, level sensor or sign starts the measuring again. Check *Used now* and the plan after turning the switch on; turn it off to go back to the configured
  size at once.

#### Measured standby use

Below the capacity, **Measured standby use** shows what the battery system draws on its own (`standby` in the
`analysis` attribute of `sensor.battmind_analysis`: the power in W, its direction, the days and the measurements, and
whether there are enough, and `plan`: whether the plan counts on it and why not). The plan counts on it only with the
switch *Count standby use in the plan* (the last point below).

- **Where little else can hide in it.** It is measured while the battery rests at its configured minimum level, the
  level has stood still for at least 15 minutes (the edges of a rest are left out: the last of a discharge for the
  house, or a solar trickle, that the level does not show yet) and the battery's power sensor still shows a steady
  draw between 5 and 150 W for at least 30 minutes. A draw that varies is the house still being supplied, not
  standby; below the configured minimum (an inverter with a lower floor of its own) nothing is measured. A long rest is
  measured in windows of at most 3 hours; a rest that has not lasted 30 minutes at an hour end is measured whole later.
- **Slow and steady.** Each day gives one value (the median of its measurements) and the figure is a moving average of
  the days that follows the newest ones. It is shown as measured after at least 6 measurements on 3 different days.
- **The direction tells where it goes.** *Into the battery system* means the sensor shows the draw as charging: that
  energy is bought from the grid (or taken from the sun) and is not in the house consumption, because the battery's
  charging is never counted as consumption. *Out of the battery system* means the sensor shows it as discharging: it
  is already in the house consumption.
- A changed power sensor, level sensor, sign or minimum level starts the measuring again.
- **Settings → Battery → Count standby use in the plan** (off by default; the switch is also above the figure)
  decides whether the plan counts on it. On, the level forecast and the optimisation count it every hour: the solar
  surplus the battery does not take covers it first (a sale less), a grid charge hour buys it with the charge (a full
  battery stays full), else it is taken from the battery above the minimum level and bought at the minimum level. So
  holding energy for many hours costs what the standby use takes. Without *Solar surplus charging* the plan knows no sun, so
  then it is taken from the battery or bought. A planned sale leaves it room above the level it may not sell under, a
  storm warning's level counts it, and the plan summary in the overview shows what of it is bought as its own item.
  Only a full charge charges into less than about 0.1 kWh of room: the plan never runs a smaller grid charge. It is only counted when the figure is measured (enough days and measurements), flows into the
  battery system (out of it, it is already in the house consumption) and the measured round trip loss (*Use measured
  loss*) is not in use: the days that loss is measured on hold the standby use already (with efficiency curves in both
  directions that loss is not used, so it does not stop it). The line under the figure says whether it is counted, or
  which of these stops it. Leave it off when the battery system takes its standby use from the grid also above the
  minimum level: the plan would lose energy the battery keeps. A measured efficiency curve in use (no configured one)
  is measured while the battery charges or discharges at a power from its lowest step up, so it already holds the
  standby use of that time: the house or the sun at such a power leaves out the hour's standby use, a grid charge or a
  sale the part of the hour it runs. A sale still keeps room for all of it, and a storm warning's level keeps it.
  Standby use taken from the battery carries no wear cost. The rules'
  own profit checks (the price of the energy in the battery for a sale, and the pairing of *Buy to sell*) do not count
  it; the optimisation does. The
  [what-if simulator](what-if-simulator.md) does not use it; it has its own *Battery standby power*.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/battery-efficiency.png" alt="Charging and discharging efficiency by power" width="760"></p>

</details>

### History

The required battery level until the next charge (48 hours) and kWh charged by solar (7 days).

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/analysis-history.png" alt="The History section with the battery level history and the kWh charged by solar" width="100%"></p>

</details>

### What-if simulator

<details markdown="1">
<summary>Screenshot of the whole What-if page</summary>

<p align="center"><img src="images/dashboard-what-if.png" alt="The whole What-if page of the BattMind dashboard with the inputs, the scenario rules and the results" width="100%"></p>

</details>

The **What-if** tab runs the [What-if simulator](what-if-simulator.md) from entities and the integration's
cards. A short note on current versus scenario and a **Read more** explain the controls. The
controls come first: the inputs, and the scenario rules in the same sections as on the Settings tab
(Control, Profit requirements, Charging, Discharging, Selling and Solar). Under the **Results** heading
follow the status and result with the net bill
[with and without solar and battery](what-if-simulator.md#with-and-without-solar-and-battery) and the monthly chart, the module comparison, the capacity interval and the
rules table; the last three are hidden until the result has that part. The charts of a battery size,
the profit per added kWh and the payback show their values when you hover over them. A
link at the bottom opens **Settings → Developer tools → Actions** with the **battmind.what_if** action
preselected (requires an administrator) for the settings the tab does not have.

Current is an estimate assuming the current setup throughout the historical period, not the actual
historical result. Focus on the difference between current and scenario; it too is an estimate.

- **Inputs:** *What-if – History (days)*, *Solar production* (%, the scenario's in percent of
  the measured; only with a solar production sensor), *Battery size (kWh)*, *Battery standby power* (optional, W: added
  to the bill of every setup with a battery), *Share expected in practice* (optional, %), *Price of current battery* (optional:
  what your current battery cost in total, with inverter and installation), the switch **Compare a range of battery
  sizes** with *From*, *To* and *Step*, and the switch **Compare battery modules** with *Module capacity*,
  *Price per module* and *Additional modules*. The switch **Also simulate the sizes without solar** (only with a solar
  production sensor) adds what each of those sizes saves without solar panels. The first two switches decide whether the range and the module
  entities are used; a range has at most 12 sizes. The switch **Run simulation** starts a calculation (one at a time) when it is
  turned on and requests cancellation when it is turned off, and the status entity shows *idle*, *running*, *stopping*,
  *stopped* or *failed*. Only these entities and the scenario entities below are used by a new
  calculation; they never change the planner's settings, are not part of a backup and do not trigger a
  planning run.
- **Rules and settings in the scenario:** one *current / on / off* selector for each rule switch, one
  number for each setting (reserve, minimum profit per kWh, minimum total profit, minimum kWh to sell,
  cheap price periods, rise thresholds, maximum age of kWh) and a text for the excluded selling hours.
  A selector on *current* and a number or text with no value (*unknown*) use the current setting, so only
  what you change is applied to the scenario; Current always uses the current settings. A number set to 0
  is a real value, not "current". **Reset to current** clears all of them. Rules the inverter cannot support
  are not shown, and a rule that needs an action the battery cannot run is never a scenario value.
- **Progress:** while a simulation runs, a section between the Selling section and the **Results** heading
  shows the message (loading phases, the real simulation progress and a remaining-time estimate once
  enough progress has been measured) and a bar that follows the *What-if progress* sensor: the sensor is the
  percent done (0 when nothing runs, 1 to 100 while it runs), and the bar shows it with its own *Read more*.
- **Result:** a status line while it runs, stopping, failed or stopped, the completion time and selected
  values, the simulated period, warnings for missing hours, estimated or unavailable tariffs, unknown
  selling costs and missing sell prices, a summary of the Current and Scenario profit and their
  difference, and a table of profit and net bill. The calculated bill includes wear, an entered standby
  consumption and the value of the energy remaining in the battery; battery purchase cost and fixed fees are
  excluded. The payback of the module comparison does not deduct wear (see below). Below the table: the standby energy and cost (or that it is not included), the round-trip loss
  each column used, and the full cycles and kWh out of the battery (AC side) per year. With a share expected
  in practice also the gain, and in the module comparison the whole battery's payback, with that share: a
  rough estimate next to the unchanged figures. The share of the gain is taken after wear; the payback takes
  it of the saving before wear, and is marked with ⚠️ when the expected gain after wear is below 0. The result is
  historical hindsight, not a forecast.
- **Months:** for periods longer than three months, a table and a bar chart show the gain per calendar
  month for Current, Scenario and the difference, so you can see when in the year it pays most. Bold marks
  the best month; months with few hours are incomplete and the figures are not a forecast. A range and a
  module comparison add the same monthly view for up to six sizes or module counts (gain versus zero extra
  modules). These charts are only shown when the last result has them (three binary sensors tell the
  dashboard).
- **Charts:** all charts are the integration's own chart card, drawn in the style of ApexCharts Card, so the values show when you hover over them. The
  profit by battery size, the profit per added kWh and the payback charts do not have a time axis: BattMind
  places each battery size (or year) on one day of the chart and replaces the axis and tooltip labels, so
  the chart shows sizes and years. Currency is shown with two decimals and kWh with one decimal on the whole
  tab. The line patterns tell the payback lines apart without colour.
- **Range:** the table shows each simulated size with its profit, bill, the change in profit from the
  previous size and the change per added kWh, and highlights the highest total profit and the highest
  profit per added kWh (including ties); these are historical comparisons, not a recommendation or a
  measure of investment return. The profit chart plots the profit of each size; each point of the
  per-kWh chart is the average of the interval named under it, not the profit of a battery size. The
  colours are relative to the shown values, red for the lowest and green for the highest (green can be
  negative): the profit line is coloured segment by segment by the profit per added kWh of that segment,
  the per-kWh line and its dots by their value. A note under the chart explains the colours; there are no
  colours (a plain line) when the values are all equal or one is missing. Values
  between points are estimates. The per-kWh figures use rounded profits and can be imprecise for very
  small steps.
- **Rules table:** the rules and values used by Current and the scenario, taken from the completed
  simulation (not from the live settings). Enabled rules are permitted but do not necessarily execute; a
  dash marks an inactive rule or a zero-capacity case. Older saved results without rule values must be run
  again. The table shows the configured control mode; an optimizer that does not converge can fall back
  to rules for individual planning windows.

Without the module comparison, an entered *Price of current battery* adds a short block under the results:
what the current battery saves per year against no battery before wear, when it has paid for itself, and with a
share expected in practice that time too. It needs the same history and prices as the module comparison's yearly
figures and warns (⚠️) when the saving does not cover the wear, on the same terms as described for the module
comparison below.

The optional module comparison shows historical gains alongside annual estimates and simple payback when
sufficient history and selling data are available. Missing hours can be estimated from the same or
nearest reference months; missing seasons increase uncertainty. It answers two different questions, and
the section keeps them apart:

- **What does the last added module earn on its own?** This is what matters when deciding whether to
  buy more: the module's price divided by the extra yearly saving it adds on top of the previous size
  ("module alone" columns of the table, and the last-module time in the graph legend).
- **What does the whole battery earn against no battery at all?** The current battery plus the added
  modules, priced together, against having no home battery ("whole battery" columns, and the total time in
  the graph legend). This time is an average of the current battery and the added modules, so it is
  shorter than the module-alone time only when the current battery pays back faster than the module does
  (the summary says so only then, and not with an entered price of the current battery). Without an entered price of the current battery it only answers how long
  the whole battery would take to pay back if bought today.

**Payback is calculated from the saving before wear.** The wear setting is the battery price spread over the
energy the battery can deliver in its lifetime, so deducting it from the yearly saving and then dividing the
purchase price by the rest would count the price twice. The "per year" columns, the payback times, the
summary and the chart of the module comparison therefore add the wear back; the historical gain column, the
main table, the ranges, the months and every bill still include wear, and wear still decides in the
simulation when the battery is used. Compare the payback with the warranty. When the yearly saving does not
cover the wear (the gain after wear is below 0), the payback is longer than the price divided by the yearly wear
at the wear cost used in the simulation (a what-if override counts). That is the battery lifetime when the wear
cost was set from the same price; with a higher payback price, for example with inverter and installation, the
mark can be missing, and with a lower one it can show too early, so compare with the warranty. Such times are marked with ⚠️ in the table, and the
summary says so for the current battery and the first extra module. With a wear setting well below price / lifetime energy, for example the default, this rarely shows.
A larger battery can also deliver fewer kWh and so wear less; the saving before wear is then smaller than the
gain after wear, and a module with a small gain can show no payback. A saved result from an older version keeps
the saving after wear and asks for a new run.

A short plain-language summary fills in the numbers of the run: the current battery's price, yearly
saving and payback; what the first extra module costs, earns and pays back on its own; and the whole
battery's payback with a reminder to use the module-alone time when considering buying more. A sentence
is left out unless every number in it is known (never replaced by 0). The table has one row per battery
size, with the historical gain from the previous size, then the module-alone columns (extra yearly saving
before wear, module price, simple payback) and the whole-battery columns (total price, saving per year before wear against no
battery, payback). The whole-battery columns are "—" when the current battery's price or the yearly bills
are unknown. The current battery is priced at the same price per kWh as a module, unless *Price of current
battery* is above 0 (it also needs a current battery and a module price above 0); the summary and the note under the chart say
which one is used.

The payback chart shows the accumulated cost over time at a constant yearly bill. A grey dashed line is
without a battery: it starts at 0 and rises with the whole estimated yearly bill. The current battery and
each extra module count have one line each: it starts at the purchase price (the current battery plus the
added modules) and rises with the yearly bill with that setup, without wear. The legend names each line with its battery
size in kWh: the current battery has one time; each extra module count has the whole battery's time
("total", where its line crosses the grey line) and the last module on its own (where its line crosses the
line before it, the table's simple payback; with a strict one-year window the chart can be slightly
longer), both counted from the start. The chart shows at most 30 years. It is not drawn when the current
battery's price or the bill without a battery is unknown, or when the module price is 0 (a missing price
is never treated as 0); without a current battery only the grey line and the extra module lines are drawn.
These are historical estimates, not predictions. Module prices exclude installation and other investment
costs; an entered price of the current battery holds what you included in it.

The last successful calculation for each BattMind instance is
saved with its completion time and selected values, shown by the **What-if** result sensor and kept
after a page refresh or Home Assistant restart, whether it was started from the tab, Developer tools or an
automation. A failed or stopped calculation does not replace the previous result, and the dashboard shows
its status and the reason instead of persistent notifications (calculations started through the action
still use persistent notifications). Cancellation can take time while an ongoing history query or
planning step finishes.

## Editing the dashboard

You can edit the dashboard like any other (**Edit**, or **⋮ → Raw configuration editor** to copy it). Once
you save your changes, your version is kept, and dashboard changes in later updates of the integration no
longer show up. Press **Reset dashboard** (on the integration's device, administrators only) to throw your changes
away and go back to the generated dashboard.

## Using the cards on your own dashboard

The cards of the generated dashboard can be added to any dashboard of your own. The chart card and the status card are in the card
picker (**Edit → Add card**, search for "BattMind"); the others are added with their type (`custom:battmind-heading-card` and so on). Every card has a
visual editor, so no YAML is needed.

- **Chart card** (`custom:battmind-chart-card`): choose the chart under **Chart**. It finds the integration's sensor by itself; with
  several entries (instances) choose the sensor of the one you want. **Title**, **Period** (for example `24h`, `7d`, `400d`), **Height**,
  **Numbers on a click on a column**, **Zoom buttons** and **Effects** are optional. A chart that is the same as on the generated
  dashboard differs in a few things: the texts follow the language of Home Assistant, the plan charts reach as far as the plan does,
  and the price unit is Home Assistant's currency until you give one. Some charts take extra settings, each only for the charts that use it:
  **Price sensor** (the buy price of your price integration; the price chart cannot be drawn without it), **Price unit** (for
  example `kr`; empty uses Home Assistant's currency),
  **Solar forecast** (Solcast's sensor for today; empty uses Solcast's default names, if they exist), **Battery level** and **Battery power** (the "you are here"
  markers; empty leaves the marker out) and **With refund** (turn it on when the integration has a refund: the chart then says the buy prices are less the refund; the card cannot see it itself).
  A chart that cannot be drawn says in the card what is missing.
  The price chart also comes in parts for a page that needs one: **Electricity prices only**, **Solar forecast** and **Prices and battery plan** (the price chart without the solar forecast).
- **status card**, **heading card**, **markdown card**, **progress card** and **calendar card** have visual editors too.
- In YAML a chart card is `type: custom:battmind-chart-card` with `preset: <name>` and, if you want, `entity:` and the options above. Open
  **Show code editor** after choosing a chart in the visual editor to see its name. A chart card with `series` of its own (the
  ApexCharts-style config) still works and is edited in YAML.

Your own dashboard and a saved copy of the generated dashboard are not changed by this: the generated dashboard keeps using its own
full chart configs.
