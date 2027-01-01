# FAQ and troubleshooting

<!-- {% raw %} -->

Start with the plan on the dashboard: every hour has a reason, and clicking it shows the numbers behind
the decision.

## Why doesn't it charge now, although the price is low?

One of these is usually the reason:

- **It doesn't pay.** A grid kWh has to be used later at a price that covers the charge price, loss, wear
  and **min. profit per kWh**. At 0.80 kr with 10 % loss and 0.10 kr wear, the energy has to be used in
  hours above 0.99 kr. See [the cost of a kWh](how-it-works.md#the-cost-of-a-kwh-from-the-battery).
- **There is no use for it.** Only what the house will use (or what can be sold with profit) is charged.
  If the battery already covers the coming expensive hours, nothing more is charged.
- **The sun will fill it.** Grid charging leaves room for the forecast solar surplus.
- **It isn't one of the cheapest periods**, or it costs more than *increase for cheapest price* above the
  day's cheapest hour.

### The reason in the plan

On a day without a charge from the grid the plan (📅 on the overview) says why, under the line of that day. For today it is the rest
of the day. The reason is read off the plan itself: BattMind tries a charge in the best hours of the day in the optimiser's own
figures and sees what it would have changed. It can be:

| Reason | What it means |
|---|---|
| The price | The best hour and its buy price, what the power has to be worth afterwards (with charging and discharging loss, wear and **min. profit per kWh**), what the plan could get for it, and what is missing |
| A later charge | The plan charges in a cheaper hour instead: both hours and prices |
| The need is covered | The battery, or the battery and the expected sun, covers the house until the plan ends |
| The sun | Power from the grid would take the room the sun is expected to fill |
| No room | The battery is full in every hour of the day |
| Closed hours | The hours that could be used are [quiet hours](rules/charging.md#-quiet-hours) or hours you have closed |
| Switched off | The rules that charge from the grid are switched off, or a charge would have paid with the one that is named. Or the setup says the system can't charge from the grid |
| A sale that is stopped | The power could be charged and sold later at a profit, but the rule *Buy to sell* is switched off, or the sale does not reach the **min. total profit**. The hour and the price of the sale are shown |
| No prices | There are no prices for the day, or the battery level is unknown. When only some hours lack a price, their number is added |

When the reason can't be told for sure, the plan says so instead of guessing, for example when a later sell price would pay for the
charge and something else keeps the sale out (an hour you have excluded, the reserve, the minimum kWh to sell). This is more common when the rules control the battery
and not the optimiser, because the rules have no common calculation to try a charge in. The main fuse is not one of the reasons: it
limits a charge while it runs, and the plan does not count on it.

## Why does it charge to the maximum level although it doesn't pay?

If *Recommended full charge every* is above 0 and more days than that have passed since *Last full charge*
(the battery last reached its maximum level minus 1 %), BattMind plans a 💯 [full charge](rules/charging.md#-full-charge)
in the cheapest hours before the end of tomorrow (before the end of today when the full charge is already a
day overdue), whatever *Min. profit per kWh* says. When BattMind has no *Last full charge* and finds none in the
battery level history, the battery counts as a day overdue. It is meant for LFP batteries that need it. Set the
number to 0 to switch it off.

If the hour is marked ⏰, you have turned on *Battery level target*: the battery is charged to the level you chose before the
time you chose, also when that doesn't pay. The plan overview shows what it costs extra. Turn the switch off to get the
cheapest plan again. See [battery level target](rules/charging.md#-battery-level-target).

If the hour is marked 👆, somebody has [chosen that hour](rules/charging.md#-choose-an-hour). *Remove all chosen hours* on the
dashboard gives every hour back to the plan.

## It planned to charge tonight, but the battery wasn't charged in the morning

Usually the plan changed during the night. BattMind recalculates the plan every few minutes, and it moves
or drops the charging when something it depends on changes:

- **The prices changed.** Forecast prices (e.g. Carnot) and hours filled from the price database are
  replaced by the real prices when they are published, and a cheaper hour – or no profitable one – may turn up.
  The [price forecast analysis](dashboard-analysis.md#price-forecast) shows how far off the forecast usually is.
- **The consumption or the battery level differs** from the forecast, so less (or nothing) was needed.
- **The solar forecast changed.** More expected sun means less grid charging, because solar charges first.

To see what actually happened:

- open the history of `sensor.<prefix>_powerwall_action` (*History* or the entity's dialog): it shows when
  the action was `grid_charging` during the night
- `sensor.<prefix>_current_charging_rule` and its history tell why
- the overview shows the plan as it is now, with a reason for every hour
- [Planned against actual](dashboard-analysis.md#planned-against-actual) in the analysis compares the plan
  from the evening before with what was charged

If the action was `grid_charging` but the battery didn't charge, the automation or the inverter is the
problem – check the blueprint's trace (*Automations → ⋮ → Traces*).

## Why is the action `force_solar_only_charging` in the night?

The energy in the battery is saved for more expensive hours (e.g. the morning or the next evening), or
using it now wouldn't pay for what it cost. The reason is in the plan (⏳ or 🚫).

## Why does it sell less than I expected?

- The plan shows the reason on a day without a sale, under that day's line in the plan (📅 on the overview). When the
  optimiser is in control, the reason is the optimiser's own: its best sell price of that day (for today: of the rest of the day, in the hours it may sell in) against what the energy in
  the battery costs with loss and wear, so either the sell price does not beat that cost, or the optimiser's plan still did
  not sell at a higher price. The rules' limits do not apply to the optimiser's plan, and no rule reason is shown then.
  When the *Sell excess kWh* rule decides, the reason is either *No excess kWh available to sell* (with the battery kWh that
  could be sold against the minimum kWh to sell), or *No good times to sell excess kWh*. The second one gives the best hour
  the battery could sell in: its sell price, what the energy costs with loss and wear, and the minimum profit per kWh. When
  the price pays, it names the ONE limit that stopped that hour (the reserve, the minimum kWh to sell, the minimum profit per
  kWh or the minimum total profit); when that best hour is on another day, the date is shown too. The reason is the planner's
  own check, not a second calculation, and it disappears as soon as the plan sells on that day.
- The sell price is usually much lower than the buy price (tariffs and taxes). Selling only pays when it
  beats using the energy in the house.
- **Min. kWh for export**, **min. total profit** or **excluded sell hours** stop small sales.
- The energy is needed before the battery is charged again.
- In the first days BattMind is still [learning the consumption](how-it-works.md#learning-the-consumption)
  and doesn't sell or block solar charging at all.

## The battery level forecast is wrong

- Check the sign of the **battery power** sensor: positive while discharging. Otherwise enable **Invert**.
- Check whether the **house consumption** sensor includes the battery's charging/discharging, and tell the
  setup. Under *Configure → Home battery* the last page (*check page*) suggests all three from the recorder's
  history: tick *Detect again* to look again after a change.
- In the first days the consumption and solar history is thin. Without long-term statistics for the house
  consumption (`state_class: measurement`) the consumption history starts from the installation. See
  [Forecast accuracy](dashboard-analysis.md#forecast-accuracy) after a week.
- **The battery level shows 0 % or another number the battery cannot have reached** (for example after the inverter
  integration reconnects): BattMind keeps the last believed level until the sensor has shown the new level for 10 minutes in
  total; time without a reading does not count. A reading more than 2 points outside 0–100 % is no level. See
  [how it works](how-it-works.md#when-something-goes-wrong).

## The measured loss is much higher or lower than expected

It is measured with the battery power sensor. A wrong sign, a sensor in kW labelled W, or a sensor that
also includes the inverter's own consumption gives a wrong loss. Check the sensor before you change the
configured loss.

## The solar forecast from Forecast.Solar or Helios Forecast is not used

BattMind reads the forecast that the integration gives the Energy dashboard. When it gets none, the log has a warning
*No solar forecast from forecast_solar (…)* (or `helios_forecast`) with the reason, once until the reason changes,
and the solar surplus is planned from the weather forecast and the stored solar history only (an hour with neither
counts as no sun). Usual reasons:

- the integration's config entry is not loaded (still starting, or its setup failed): check it under
  **Settings → Devices & services**
- Forecast.Solar with several roof planes: one plane listed with the selected one in the Energy dashboard's solar
  source is not loaded. BattMind never uses half a forecast, so it waits for every plane
- the forecast covers no whole hour yet
- *the times of the forecast can't be told for this version of Home Assistant*: the Forecast.Solar integration does
  not give its forecast the way your version of Home Assistant should (for example a custom copy of it), and BattMind
  would rather use none than one shifted by an hour. Update BattMind, or remove the custom copy

Hours after the end of the forecast (the free plan of Forecast.Solar covers today and tomorrow) are always planned
from the weather forecast and the history. BattMind does not check how old the forecast is: if the integration stops
updating but still answers, its last forecast is used for the hours ahead it covers (as with Solcast), and values more
than a day old are ignored. Check the integration itself when the forecast looks stale. See
[Forecast.Solar or Helios Forecast](getting-started.md#forecastsolar-or-helios-forecast).

## What happens when prices are missing?

Single hours without a price (e.g. the days after tomorrow without a price forecast) are filled from
BattMind's own price database – the stored prices of the same hour and weekday. They are listed under
*Using offline prices for some hours* in the overview.

If the price integration is down completely, BattMind keeps the last prices for 2 hours. After that it plans with prices from its own price database:
the stored prices of the same hour and weekday. The battery keeps working, and the plan is based on real
prices again as soon as the integration is back. The dashboard shows a warning with a restart button for
the price integration. See [Prices](how-it-works.md#prices).

The database fills up over time, so right after the first installation it has little to go on – unless it
was imported from the PyScript version or a backup.

## The plan isn't recalculated

It is only recalculated when prices, the battery level or a setting have changed. Press **Force planning**
(or call `battmind.enforce_planning`) to recalculate it now.

## The battery doesn't do what the action says

E.g. the action is `grid_charging`, but the battery doesn't charge – after a restart, a lost command or
because the inverter changed its mode by itself. The blueprint's **Repeat interval** (default 5 minutes)
sends the current action again, also when Home Assistant starts, so it is put right within 5 minutes. If you
set it to 0, the action is only sent when BattMind changes it, and nothing catches a lost command. See
[Repeat interval](actions.md#repeat-interval).

If the inverter runs normally although the action is a forced one, the blueprint's
[fail-safe](actions.md#fail-safe) may have ended it: BattMind has not calculated a new action for a while.
The attribute `valid_until` of the action sensor is then in the past, and the log and the charging rule show
why the calculation fails or stopped.
After a restart where BattMind is not loaded at all, the fail-safe runs normal operation too, see the link above.

If it still doesn't follow, check the blueprint's trace (*Automations → ⋮ → Traces*): did the actions run,
and did the inverter accept them?

If the inverter can't run the action at all (e.g. it can't block solar charging), select it under
*Configure → Home battery → controllable modes*. BattMind then plans without it. See
[When the inverter can't run an action](actions.md#when-the-inverter-cant-run-an-action).

## Today's charging history looks wrong

Call `battmind.recalc_charging_history_today` (or the button on the dashboard) as an administrator to recalculate
it from the power values.

## A repair says the saved BattMind dashboard uses old cards

The dashboard is drawn with the cards that come with the integration. If you saved the dashboard in the UI before
that (edit mode), your saved copy may still use ApexCharts, Config Template Card or Timer Bar Card, and it keeps them. The repair *The saved BattMind dashboard uses old cards* shows until the copy no longer uses
them.

1. Press **Reset dashboard** on the BattMind device to show the generated dashboard again, or
2. replace those cards in your copy yourself.

The repair goes away after the reset, or when the saved copy no longer names those cards.

## A database file was corrupt

Before BattMind saves a database, it checks the current file in `/config/.storage/` and copies it to
`/config/battmind_backups/storage/`. It makes one copy a day per database (a restart doesn't make an extra
one) and keeps the newest 3. A damaged file is never copied, so it can't replace the good copies.

If a database file is empty, isn't valid JSON or can't be read at startup (e.g. after a power cut), it is
moved aside as `….corrupt.<time>` and the newest good copy is restored. The log then has an error naming
both files. Data saved after that copy was made is lost, at most about a day. Without a good copy the database is treated as missing, as on a new install. You can then import
a full backup (see [Backup](https://github.com/dezito/BattMind-Integration/blob/main/README.md#backup-export-and-import-of-data)).

## One sensor for everything that needs attention

`binary_sensor.<prefix>_problem` (*Needs attention*) is on while something is wrong that you have to do something about. The
same list is on the dashboard's overview, right below the status card, only while there is something in it.

| Attribute | Contents |
|---|---|
| `count` | how many problems there are |
| `keys` | their keys, e.g. `["prices_missing"]` (they stay the same in every language) |
| `problems` | one item per problem, the oldest first: `key`, `text` (in BattMind's language) and `since` |

| Key | On when |
|---|---|
| `start_failed` | BattMind could not start (at once). When it runs on after a start that failed, this is over with the first plan that gets through, and becomes `plan_failed` when none does |
| `plan_failed` | the last calculation failed, or none has come through for so long that the action no longer counts. After two failures in a row a forced charge or sale has ended (a test you are running is not stopped) |
| `battery_level_lost` | the battery level sensor has given no number for 2 hours |
| `battery_stopped` | the battery is stopped because its temperature is out of range or unavailable |
| `sensors_unavailable` | the house consumption or the battery power sensor has given no number (unavailable or unknown) for more than 30 minutes |
| `sensors_missing`, `consumption_frozen`, `battery_sign_wrong`, `battery_power_unsigned`, `sensor_units`, `solar_sensors`, `price_sensors`, `plan_not_followed`, `battery_not_following`, `automation_off`, `export_stop_failed`, `wind_gusts_missing` | there is a [repair](#repairs) about it |
| `prices_missing` | no price source gives prices, so the plan uses the price database. The last prices are used for 2 hours first, so it is normally shown after about 2½ hours, and after half an hour when there were no prices since the start |
| `sell_prices_missing` | you have chosen a sell price sensor, but there are no sell prices, so the plan uses the price database for them. Shown after the same time as `prices_missing`. Not counted when BattMind sells nothing, or while the buy prices are missing too |
| `fuse_no_measurement` | the [main fuse](main-fuse.md) can't be measured, so nothing is charged from the grid |
| `history_failed` | the history of an hour could not be saved after three tries |

- **No false alarms.** A problem has to last 5 minutes before it counts and has to be gone for 5 minutes before it is over (10
  minutes before it counts for the main fuse, 30 for missing buy or sell prices, counted from when the plan uses the price database, 15 both ways for the temperature).
- **Unknown after a start** until the checks and the first plan have run, when there was no problem before it. A problem that was
  on the list before the restart stays there with its time until it has been judged again, so BattMind loading itself again does not
  look like a new problem. One that had not lasted long enough to count goes on from there
  when it is still there; the time BattMind did not run is not counted.
- **A repair you ignore** under *Settings → System → Repairs* is not counted: you have decided that it is no problem.
- **Not counted:** a storm warning, cheap hours, savings and what BattMind has learned (they are news), a battery level target that
  your own quiet hours keep the battery from, the holiday mode, the hint about a sell price close to the buy price, and an old saved
  dashboard.
- It works without the push notifications, and whatever you have chosen to be told about there. A flexible load and the main fuse
  entry have no sensor of their own.

An automation that sends a message when a problem comes up, with the text of every problem there is now. The tag lets a new
message replace the old one, also after a restart:

```yaml
alias: BattMind needs attention
triggers:
  - trigger: state
    entity_id: binary_sensor.battmind_problem
conditions:
  # a problem that was not there a moment ago
  - condition: template
    value_template: >-
      {% set before, now = trigger.from_state, trigger.to_state %}
      {{ before is not none and now is not none
         and before.state != 'unavailable' and now.state == 'on'
         and now.attributes.get('keys', [])
             | reject('in', before.attributes.get('keys', []))
             | list | count > 0 }}
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: BattMind needs attention
      message: >-
        {{ trigger.to_state.attributes.problems
           | map(attribute='text') | join('\n') }}
      data:
        tag: "{{ trigger.entity_id }}"
mode: queued
```

The condition compares the `keys` before and after the change. So you get a message when a problem comes up, also when it takes the
place of another one, but not when one is solved. A change from `unavailable` is left out: the sensor is unavailable for a moment while
Home Assistant restarts or BattMind loads itself again, and you have been told about what is on the list then.

## Repairs

BattMind raises a **repair** (*Settings → System → Repairs*) when something it was set up with has gone wrong. The
repairs only read: they never change your automations or send anything to the battery. Three findings also make BattMind more
careful with what it measured: the wrong sign of the battery power, a battery power without a sign, and the house consumption that stands still (see below). Each one says what was found and how
to check it, and disappears by itself once the problem is gone. If you ignore a repair, it stays hidden, also after a
restart, until the problem is gone.

- **Sensors BattMind uses are disabled or missing:** a sensor is disabled in Home Assistant, or it no longer exists
  (deleted or renamed). The plan then works with missing values. It disappears when all of them are enabled and found
  again. A sensor that is enabled and has an entity registry entry is not missing, even when its state is unavailable or
  unknown: an unavailable sensor is not this repair. For the house consumption sensor, BattMind posts a persistent
  notification when it stays unavailable (see *The house consumption sensor shows the same value* below). Two minutes
  after each start, BattMind also lists the configured sensors that are still unavailable in a persistent notification.
- **Sensor units BattMind can't read:** a power sensor reports a unit other than mW, W, kW, MW or GW, or the battery
  level sensor reports a unit other than %. A unit with an h at the end (Wh, kWh, MWh) is read as the unit without it,
  so kWh is read as kW. A power sensor with no unit is read as W (the next repair checks that it fits). The repair
  disappears when every such sensor reports a unit BattMind can read.
- **The sell price is almost the buy price:** on the hours of today that have passed, BattMind judged the real sell and buy prices of the same hour (the hours with a negative or near-zero price, and the forecast and corrected prices, are left out). When at least 20 hours are judged and at least 90 % of them have a sell price of at least 95 % of the buy price, the repair is shown with the numbers. Between 50 % and 90 % the answer is not clear, so a repair that is there stays as it is; under 50 % it is cleared. Usually the wrong sensor is chosen as the sell price, or the buy price lacks its tariffs and taxes: check the price sensors under *Configure*. Net metering or fixed equal tariffs can also look like this; then ignore the repair, it changes nothing in the plan. It disappears by itself when the sell price is clearly lower than the buy price (under half of the judged hours near the buy price).
- **The export stop does not work:** the export stop sensor is on, but the *Export power* sensor of the export stop blueprint still shows an export above the limit for 15 minutes or more. The automation may not reach the inverter, may have stopped working, or the meter may show the wrong direction: check the automation (*Settings → Automations*, blueprint *BattMind - export stop*) and the inverter's own export limit. BattMind does not change the inverter. Without an *Export power* sensor in the blueprint, this repair is never shown. It disappears by itself when the export is at or below the limit for 15 minutes while the stop is on and the sun gives more than the limit (not at night, or while your solar sensor gives no number; if your stop turns the solar inverter off, the repair stays until Home Assistant is restarted); a stop that is off for only a few minutes (a change of price period) keeps the timing and draws no conclusion.
- **Power sensors without a unit:** BattMind reads a power sensor without a unit in W. The repair is raised when the
  sensor's current value is between -50 and 50 (its absolute value is 50 or less), when its values over the last 3 days (from
  the recorder history) never went above 50 either way, some of them are decimal numbers, there are at least 10 values, and
  at least two different values. Such values look like kilowatts (kW): read as
  W, they are 1000 times too small, and the plan uses far too little power. Fix it at the source: give the sensor its
  unit, for example `unit_of_measurement: kW` on a template sensor. Then run *Test my automation* on the BattMind
  dashboard. The repair is checked every hour: a current value above 50 clears it at the next hourly check, and a value above 50 that is
  only in the history can take about 6 to 7 hours, because the history is read at most every 6 hours and judged at the hourly check. It also disappears when
  the sensor gets a unit. The 10 values are needed only to raise the repair; one value above 50 is enough to clear it.
  Possible false positive: a sensor in W that stays at 50 or below with decimal values for 3 days. If the values really
  are in W, ignore the repair.
- **The battery level looks like a share:** BattMind reads the battery level in %. The repair is raised when the battery
  level's current value is between 0 and 1, and over the last 3 days every value is between 0 and 1, some of them are
  decimal numbers, there are at least 10 values, and at least two different values. Read as %, 0.85 is 0.85 % instead of 85 %. Fix it at the source:
  make the sensor report 0 to 100, for example by multiplying by 100 in a template sensor, and select that sensor under
  **Configure**. The repair is checked every hour: a current value above 1 clears it at the next hourly check, and a value above 1 that
  is only in the history can take about 6 to 7 hours, because the history is read at most every 6 hours and judged at the hourly check. The 10 values are
  needed only to raise the repair; one value above 1 is enough to clear it. Possible false positive: a battery that stays
  between 0 and 1 % for 3 days. If so, ignore the repair.
- **The battery power has the wrong sign:** the sign was right at the setup, but the battery level now rises while the battery power
  sensor says discharging, and falls while it says charging. An update of the inverter or its integration can turn it round.
  BattMind checks it every hour on the last 48 hours. The repair needs the newest 3 clear hours to agree, with both a rise and a
  fall among them, so it can take until the battery has both charged and discharged. An hour is clear when the battery flows with
  at least 300 W and its level moves at least 2 percentage points. Open **Configure**, go through the battery pages and change
  *Invert power flow*, or correct the sensor. While the repair is there, also when you ignore it, the
  [main fuse](main-fuse.md#limits-of-the-protection) counts the battery power as unknown. It disappears when the newest 2 clear hours
  fit again, or after another sensor or another sign was chosen.
- **The battery power has no sign:** the sensor shows the same sign, or 0 W, while the battery level rises and while it falls, so charging and
  discharging can't be told apart. It needs at least 2 clear hours of each in the last 48 hours, and a battery that changed direction twice. Choose a sensor that is positive one
  way and negative the other under **Configure**, or make one with a template sensor from separate sensors for charging and discharging;
  *Invert power flow* does not help. The main fuse counts the battery power as unknown meanwhile, as above, and already from the first change of
  direction (without a repair: a sign that was just turned round looks the same). It disappears when the sensor has shown both signs, or after another sensor was chosen.
- **Prices in a subunit, per MWh or per Wh:** a price sensor's unit is a subunit of the currency (øre or cent), per MWh
  or per Wh. BattMind does not convert prices, so the prices are in another scale: 100 times too large (subunit), 1000
  times too large (per MWh) or 1000 times too small (per Wh). A price sensor of Energi Data Service, Energy Price Forecast, the spot forecast
  integrations or the published-price integrations (EPEX Spot, GE-Spot, Nord Pool) in such a unit is not used: the next
  provider or the stored prices fill in. A Strømligning, Octopus Energy or tariff sensor is read as it is, so for those the plan and the savings calculation
  are wrong. Energy Price Forecast's own price per MWh is converted, and Wattcast's price sensor must give ct/kWh. Only the unit is checked. Fix it at the source: in Energi Data Service, turn off the option that shows prices in cent (English
  *Show prices in cent*, Danish *Vis priser i øre*, German *Preise in Cent anzeigen*) and set *Price calculated in*
  (Danish *Pris beregnes i*, German *Preis wird berechnet in*) to kWh in the integration's options. Or select a sensor
  with the currency per kWh (e.g. kr/kWh) under **Configure**. The repair disappears when no price sensor is in a
  subunit, per MWh or per Wh, checked every hour. If the prices really are in the currency per kWh, ignore the repair.
  In the repair text of the other languages than Danish, English and German, the Energi Data Service options are only in English.
- **You seem to be home again**, or **The holiday mode is on, but the use looks normal:** the holiday mode is still on, but the
  house has used clearly more for about a day, or its use has been near normal for three days in a row.
  Turn the holiday mode off if you are home: BattMind never does it by itself. An empty house can raise it too, for example when
  the heating runs as usual; ignore the repair then. It disappears when the holiday mode is turned off, or when the use has been
  low for one to two days. See [Holiday mode](how-it-works.md#holiday-mode).
- **The automation made from the blueprint is off:** the automation that uses the BattMind blueprint for the battery
  was switched on before, and is now turned off or deleted. A repair is only raised after BattMind has seen that
  automation on, so one you never made from the blueprint, or one kept in another file than `automations.yaml`, never
  gives a repair. It disappears when the automation is on again.
- **The battery does not follow the plan:** BattMind's plan check (see [Does the battery follow the action?](actions.md#does-the-battery-follow-the-action))
  judged at least 24 hours, at least 6 of them did not match the action, and fewer than 80 % matched. The repair lists
  the latest mismatches with the kWh charged and discharged in that hour. Hours in which the battery could not follow
  (at a limit, during the test, with missing data, or when the action changed in that hour) are not counted. Common
  causes: the automation does not run the step for that action (run the test), another app or the inverter's own
  schedule also controls the battery, a sign that is the wrong way round, or an inverter setting such as minimum state
  of charge or maximum power. The hours are counted over the last 14 days, so after a fix the repair can stay for
  several days. It disappears when at least 24 hours are judged and fewer than 6 of them mismatch, or at least 80 %
  match.
- **The battery did not do what it was asked to:** the action was *Charge from grid* or *Forced discharge*, and the battery
  power stayed under 100 W in that direction, or went the other way, for 15 minutes. It comes about 20 minutes after the action
  began, because the automation gets 5 minutes first. The repair shows each action it found, the average power and since when; it stays until the action works, so it can be about an earlier day. Common causes: the
  automation does not run the step, the inverter is in another mode or follows its own schedule, the command did not get through (a slow
  cloud), the battery holds back because it is cold, or the inverter or the battery has a limit of its own (an export, or a highest or
  lowest state of charge before BattMind's). A battery that moves 100 W or more the right way is never reported, so a sale command that
  does not arrive is not found while the battery covers the house, and a grid charge is not found while the sun charges the battery.
  It is information only: the plan and the commands stay as they are. It disappears when the battery has done the same action for
  3 minutes, or when the action has not failed again for 14 days. What is never judged is in [Does the battery follow the action?](actions.md#the-alarm-for-the-action-going-on).
- **The weather forecast has no wind gusts:** the weather entity you chose for the [storm warning](rules/storm.md#wind-gusts-in-the-forecast)
  gives no hourly forecast with wind gusts, so BattMind can't find a storm in it, and it never uses the plain wind speed
  instead. The repair comes after an hour, or after 7 days when the entity has given gusts before. Choose another weather
  entity, or leave the field empty. It disappears when the forecast has a gust again, or when the field is empty; while
  the forecast can't be read it stays as it is.
- **The house consumption sensor shows the same value:** the sensor that BattMind uses for the house consumption has
  shown the same value for at least 6 hours. The plan then uses an old value for the house consumption. Those hours, the first
  ones included, are [left out of the learned consumption](how-it-works.md#a-consumption-sensor-that-stands-still). The repair names
  the sensor, the value and since when (local time). The repair appears 6 to 7 hours after the last change, because the
  check runs every hour. Check the integration or device that delivers the sensor, and restart it if needed. Only this
  sensor is checked, because the plan uses it directly; the other sensors are not. A sensor that is unavailable or unknown
  is not judged, and an open repair stays as it is. After a start or reload nothing is deleted or replaced until the first
  check at least 30 minutes later (in practice up to about an hour), so a sensor that is still starting cannot clear the
  repair. After that the repair is deleted when the sensor
  shows another number: at once when the change happens while Home Assistant runs, otherwise at the next check. It is also
  deleted when the sensor is no longer the house consumption sensor of BattMind. If the value really stays the same, ignore
  the repair. A restart does not move the time the repair shows: the saved value keeps the earlier time. An unavailable
  house consumption sensor gets a persistent notification as well. BattMind's `is_entity_available()` (engine/engine.py)
  logs a warning at each call that finds the sensor unavailable. It posts the notification at the first call that comes
  more than 30 minutes after the first call that found the sensor unavailable, and posts it again with the same
  notification id at each later call while the sensor stays unavailable. The states that count as unavailable are None,
  `unavailable` and `unknown`. It needs an entity registry entry of an integration; a YAML template sensor without a
  unique ID gets none.

For the power and battery level repairs, BattMind keeps the list of flagged sensors in its health store, separately for
each repair. A repair goes away when none of its sensors is flagged any more and its list is complete: the list was read intact
from the store, one check judged every sensor of that repair, or the repair had not been raised yet (a fresh start). A
sensor that can't be judged (unavailable, no recorder, too few values) keeps its flag. If the store was lost while a
repair was open, it stays until one check has judged every sensor of it. The
price repair keeps no list: it goes only when every price entity has been judged.

The Strømligning and Solcast sensors have their own repairs (see [Getting started](getting-started.md)). The check runs
at startup, every hour, a minute after a sensor was enabled or disabled, when the blueprint automation changes, and when
the plan check is published again. The charge or sale going on is judged every minute.

## Report a problem

When BattMind does something wrong, create a debug file **as soon as possible** after it happened: it holds
the latest calculations, the inputs they ran with and the latest log messages.

You must be logged in as an administrator.

1. Press the button **Export debug info** at the bottom of the dashboard's **Settings** view (under *Problem or
   error?*) or on the BattMind device (Settings → Devices & services → BattMind),
   or run the action `battmind.export_debug` under **Developer tools → Actions**.
2. A notification appears with a download link (valid for 24 hours) and a link that opens a GitHub issue with
   the version and time filled in. The file is also saved in `battmind_debug/` in the config folder (the
   newest 5 per instance are kept).
3. Describe what happened, when it happened and what you expected, and drag the `.json.gz` file into the
   field *Debug file*.

<p align="center">
  <img src="images/problem-or-error.png" alt="The Problem or error? section with the Export debug info button" width="380">
</p>

### What is in the debug file

What's in the file is there so the problem can be found and the calculation replayed:

- the configuration and the settings (switches, numbers, selects)
- the state of the entities BattMind uses and of its own entities, including the plans and the overview
- the last 50 calculations with the charging rule, errors and tracebacks
- the automations made from the bundled blueprint (*BattMind - control the home battery*): their inputs (the actions you set up for your inverter),
  whether they are on and when they last ran, and the installed blueprint file when it differs from the
  bundled one
- for the entities BattMind and the blueprint automations use: the integration (e.g. `huawei_solar`,
  `fronius`, `zaptec`), the device's manufacturer, model and firmware, the integration's version and whether
  it is loaded
- the inputs of the last 2 calculations and of the last calculation that failed (states, history, prices,
  weather/solar forecast)
- the internal state and the databases (charging history, power values, price history, analysis)
- the last 1000 log messages of BattMind, and the end of the diagnostic file log when it is turned on
- the BattMind and Home Assistant versions and the time zone

### What is not in the debug file

Everything is anonymised before the file is written:

- **Passwords, API keys, tokens and secrets**: BattMind doesn't use any, and every value under a key with
  `password`, `token`, `secret`, `api_key` or `webhook` in its name is removed. `secrets.yaml` is never read.
- **Names**: names of people, Home Assistant users, the home (its name in Home Assistant) and notify services
  become `<redacted>`, also inside log messages and texts.
- **Entity names**: entity ids of other integrations are replaced by the setting or blueprint input they are used for, e.g.
  `sensor.power_consumption` instead of `sensor.my_house_consumption`; other entities become `sensor.entity_1`
  and so on. BattMind's own entities (`sensor.<prefix>_...`) are kept. Friendly names are removed.
- **Location**: Coordinates are rounded to whole degrees (about 100 × 60 km), and sunrise/sunset times to 5
  minutes. Addresses, streets, cities, postal codes, locations and Wi-Fi names are removed where they
  are stored as such. The names of your zones, and the other places your device trackers and people show right
  now, become `zone_1`, `zone_2` and so on, also in your blueprint actions and in log messages (`home` and
  `not_home` stay). A zone name in a text is only found when it is written with the same capitals and is at
  least 3 characters long. The time zone is kept.
- **Contact and network details**: e-mail addresses, web addresses (and any address with a user name in it), IP
  and MAC addresses, `.local` host names and Bearer and JWT access tokens are removed in their usual forms, also in
  log messages. Phone numbers and other host names are removed from entity attributes.
- **Device identifiers**: VINs written in capitals are removed also from log messages, VIN and serial numbers from
  entity attributes. Of devices only the manufacturer, model and firmware are exported: not their names, serial
  numbers or identifiers, and not the names of integration entries.
- **Services**: service names such as `number.set_value` or `zaptec.limit_current` are kept, so the blueprint
  actions can be read; notify services and scripts are named after your things and are replaced.

What remains is your energy data (consumption, prices, plans and history) and how your setup is built
(blueprint actions, integrations and device models). A log message or a text can hold something the
anonymisation doesn't recognise, so open the file (it is gzip compressed JSON) and check it before you upload it. BattMind never sends anything by itself; the
file only leaves your Home Assistant when you upload it.

## Logs and debug info

- Turn on **Diagnostic file log** under **Configure → Advanced**. The log is written to
  `battmind_<prefix>.log` in the config folder (2 MB, 3 rotated files).
- Or enable debug logging in `configuration.yaml`:
  ```yaml
  logger:
    logs:
      custom_components.battmind: debug
  ```
- Call `battmind.debug_info` under **Developer tools → Actions** (administrators) to see the internal state as a
  notification, which every user of Home Assistant can read. It is **not** anonymised, so don't post it; use the
  debug file from
  [Report a problem](#report-a-problem) for issues.

<!-- {% endraw %} -->
