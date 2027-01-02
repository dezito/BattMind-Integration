# Actions and battery control

<!-- {% raw %} -->

BattMind sends **no commands** to the inverter. It sets `sensor.<prefix>_powerwall_action` to what the
battery should do right now, and your automation makes the inverter do it.

## The six actions

| Action | The battery should | Typical inverter setting |
|---|---|---|
| `battery_stopped` | stop charging and discharging because the configured temperature is unsafe or unavailable | stop forced modes, set charge and discharge power to 0 |
| `grid_charging` | charge from the grid now | forced charge from the grid at full power |
| `force_discharge` | discharge to the house and sell the rest to the grid | forced discharge at full power |
| `discharge_allowed` | **run normally** – BattMind doesn't really control the battery in this state | the inverter's normal self-consumption mode: charge from solar, discharge to the house |
| `force_solar_only_charging` | charge from solar, but not discharge – the energy is saved for later | discharge power 0, no grid charging, charge power max |
| `blocked_solar_charge` | not charge from solar – the surplus is sold | charge power 0, discharge power max |

`discharge_allowed` is the normal state. Most hours of the day are in it, and the battery simply does what
the inverter does on its own. BattMind only steps in with the other five actions.

Why the battery is in an action is shown in `sensor.<prefix>_current_charging_rule` (e.g. *Charging up to
💸*) and in the plan on the dashboard.

### When the inverter can't run an action

Not every inverter can run all the actions. Select the ones yours can't run in the configuration
(*Configure → Home battery → controllable modes*). `discharge_allowed` and `battery_stopped` are always
used. BattMind then never plans an unsupported action, neither with the
[optimiser](rules/optimizer.md) nor with the rules, and the rules that need it count as off:

| Unsupported action | Rules that count as off |
|---|---|
| `grid_charging` | cheapest periods (and fill up), most expensive periods, required before max level, negative prices, buy to sell, full charge |
| `force_discharge` | maximise profit, sell excess kWh, before the sun, buy to sell. *Max. kWh age* still uses old energy, but can't sell it (selling needs force discharge) |
| `force_solar_only_charging` | profit only, prioritise by energy cost, maximise profit. These hold energy for a later hour, which needs a battery that can stop discharging |
| `blocked_solar_charge` | optimise solar charging |

The switches keep their value and get the attribute `unsupported_action`, so they work again when you clear
the selection. The generated dashboard hides them under **Settings**, together with the settings only those
rules use (the cheap price periods with `grid_charging`), and a section left without settings is hidden
with its *Read more*. A dashboard you have edited in the UI is not changed: press *Reset dashboard* (as an
administrator) to get the generated one. The what-if simulator uses the same limits. If an unsupported action is somehow still due,
BattMind runs `force_solar_only_charging` instead of `grid_charging` or `blocked_solar_charge` (if the
inverter supports it), and `discharge_allowed` otherwise. The planned hours in the attributes follow it: with
`force_solar_only_charging` unsupported, `force_solar_only_charging_timestamps` is empty and the hours that
would have been in it are in `discharge_timestamps`.

Leave the blueprint's field for an unsupported action empty.

## The blueprint

The blueprint **BattMind - control the home battery** is installed with the integration and works with all
inverters, because you choose what happens with Home Assistant's normal action editor.

Others may already have set it up for your inverter: see
[Blueprint setups](https://github.com/dezito/BattMind-Integration/discussions/categories/blueprint-setups). Paste a
setup under *Settings → Automations & scenes → Create automation → ⋮ → Edit in YAML* and change what is
marked `TODO`. When yours works, share it there with **New discussion**, so the next one with the same
inverter can copy it.

### BattMind

| Input | Meaning |
|---|---|
| BattMind action | `sensor.<prefix>_powerwall_action` |
| Repeat interval | run the current action again with this interval (default 5 minutes, 0 = off). See [below](#repeat-interval) |
| Custom triggers | extra triggers that run the current action again, e.g. a change on an inverter entity |
| Fail-safe, Wait for an unavailable action | end a forced mode when BattMind stops. See [Fail-safe](#fail-safe) |
| Grid charge limit (main fuse) | optional: `sensor.<prefix>_grid_charge_limit`. *Charge from grid* then charges with `{{ grid_charge_power }}` (W) and is sent again when the limit changes; at 0 *Solar charging only* runs instead. See [Main fuse](main-fuse.md) |

### Actions

One field per action: **Stop battery**, **Charge from grid**, **Forced discharge**, **Discharge allowed
(normal operation)**, **Solar charging only** and **Solar charging blocked**. Typically *Number: Set value* on the battery's max.
charge/discharge power, *Switch: Turn on/off*, or a service from the inverter integration. Fields left
empty do nothing.

The steps of an action run right after each other. If the inverter doesn't take commands that close together
(e.g. over Modbus or a slow cloud), add a *Delay* step (e.g. 2 seconds) between them in the action. That is
safe: if BattMind changes action during the delay, the run starts over and sends the whole new action.

Tips per action:

- **Stop battery** - stop forced charge/discharge and set both maximum powers to 0. This action must be
  configured before you select a temperature sensor. It is a secondary safeguard, not a replacement for
  the battery management system or the manufacturer's temperature protection.

- **Charge from grid** – if the inverter's forced charge needs a duration or a target level, use a long
  duration (e.g. 120 min) and a target of 100 %. BattMind stops the charge by changing action when the
  planned kWh are in. Choose the power so the house and a car still fit within the main fuse, or let the
  [main fuse limit](main-fuse.md) set it.
- **Forced discharge** – the same: BattMind changes action when the sale is over.
- **Discharge allowed** – stop any forced charge/discharge and set the charge and discharge power back to
  max. Without this, a forced mode from an earlier action keeps running.
- **Solar charging only** – stop forced charge/discharge, set the discharge power (and grid charging) to 0,
  keep the charge power at max.
- <a id="blocked_solar_charge"></a>**Solar charging blocked** – set the charge power to 0 and keep the
  discharge power at max. It is only used when [optimise solar charging](rules/solar.md#-optimise-solar-charging)
  is on, and only in hours with solar surplus.

### EV (optional)

Without this, the battery may discharge into the car while it charges – the car is just another consumer.
If you don't want that:

| Input | Meaning |
|---|---|
| EV charger power | one or more power sensors of the chargers, in W or kW |
| Car is charging above | above this power (default 1000 W) the car counts as charging. The change has to last 30 seconds |
| While the car is charging | runs instead of *Discharge allowed* and *Solar charging blocked* while the car charges, e.g. discharge power 0. *Charge from grid*, *Forced discharge* and *Solar charging only* still follow BattMind |
| Allow discharging into the car when | while this entity is on, *Discharge allowed* runs as normal, e.g. Cable Juice Planner's `switch.cjp_<car>_powerwall_discharge_above_needed` |
| Only above this battery level | together with the battery level sensor: only allowed while the battery is above this value, e.g. `number.cjp_<car>_ev_charge_after_powerwall_battery_level` |

Tip: with Cable Juice Planner, BattMind leaves the car's charger out of the consumption forecast by itself
(**Ignore Cable Juice Planner chargers** on the consumption page, on by default). For any other charger, add its
power sensor under **Ignored consumers** in the BattMind setup, but only when the house consumption sensor includes
that charger: a charger on its own meter is not in it, so there is nothing to subtract.

### Repeat interval

By default the current action is sent again **every 5 minutes**. Without a repeat, the action is only
sent when BattMind changes it – so if a command is lost (the inverter's cloud doesn't answer), the inverter
changes its mode by itself, or the settings are changed elsewhere (e.g. in the inverter's app), nothing puts
it right until the next change of action. The repeat catches that within 5 minutes.

Change it if your inverter needs something else:

- **Modbus:** some batteries fall back to their own mode if no command arrives. Repeat every 30 seconds.
- **Huawei Solar:** forced charge/discharge runs for a given duration (e.g. 120 min) – the 5 minutes renew it
  long before it runs out.
- **0 = off:** only if every command reliably sticks, and the inverter never changes mode on its own.

The repetition starts over every time BattMind changes action, and also when Home Assistant starts or the
automations are reloaded (not with 0). With 0 nothing is sent then, but the fail-safe below watches a forced mode
again, so a reload does not stop it. Charging from the grid with the [main fuse limit](main-fuse.md) is the exception:
it is sent again with the limit of now, also with 0.

### Fail-safe

An action is a decision for now. If BattMind stops making new ones, a forced mode must not go on. Every
successful calculation sets the attributes `updated` and `valid_until` on the action sensor: it counts for
three planning intervals, at least 15 minutes. A calculation that fails renews neither.

BattMind also ends a forced mode itself when the calculation fails twice in a row: the action sensor changes to
`discharge_allowed` (`battery_stopped` when the temperature is unsafe or unknown). Charging from the grid ends at the first
failure in a [quiet hour](rules/charging.md#-quiet-hours), or an hour you have closed, that the last plan did not need. A running
[automation test](#test-your-automation) is left alone. This works with your own automations too, but not when
BattMind hangs or does not run at all: the fail-safe below covers that.

This also holds after a restart of Home Assistant or a reload of BattMind. BattMind remembers the action it last
showed, so a forced mode from before is ended when no calculation succeeds twice in a row afterwards, or at once
when the start fails so early that no calculations are scheduled. The old action itself is never shown again. A **Stop
battery** from before stays, except one that [the automation test](#test-your-automation) was holding when the
restart came. Without a stored action, BattMind reads the last one from the recorder; if the recorder has none (the sensor is
excluded or its history purged), nothing is known and nothing is ended.

Data that can't be collected for a calculation (e.g. from a forecast integration) counts as a failed calculation
too, without the reload of BattMind that repeated failed calculations otherwise cause. A weather integration that
fails only means there is no forecast.

If BattMind is not loaded at all, nothing in it runs: only the blueprint's fail-safe below can act then.

The blueprint runs **Discharge allowed** (while the car charges: *While the car is charging*) instead of
`grid_charging`, `force_discharge`, `force_solar_only_charging` or `blocked_solar_charge` when

- `valid_until` has passed: BattMind is there, but hangs or its calculation keeps failing. It is noticed
  within about a minute, whatever the repeat interval is. It is run again with the repeat interval (once
  with the repeat off), and the real action is back within about a minute after BattMind calculates again.
- the action sensor stays `unavailable` or `unknown` for **Wait for an unavailable action** (default 15
  minutes) while the automation runs a forced mode: the integration is stopped, disabled or doesn't start. It is
  run once.
- BattMind is not loaded after a Home Assistant start: the sensor stays `unavailable`, or is missing, for the
  same wait. It is run once, also with the repeat off. A reload of the automations does not count. A BattMind that is
  loaded but has not calculated yet shows `unknown` and is left to itself.

After either of the last two, the automation stays and follows the car until BattMind has an action again: it runs
*While the car is charging* or **Discharge allowed** when that choice has changed for 30 seconds. Saving a change to that automation ends this.

| Input | Meaning |
|---|---|
| Fail-safe | on by default. Off: nothing is changed, and the last action keeps being repeated while the sensor shows it |
| Wait for an unavailable action | minutes before an unavailable action ends a forced mode (default 15) |

**Stop battery** is the temperature safety. A running automation that sent it never changes it. With the sensor
unavailable, no temperature is watched either, so the battery stays stopped until BattMind is back.

> **One exception:** when BattMind is not loaded after a Home Assistant start, the automation does not know what
> it sent before, so **Discharge allowed** can also lift a **Stop battery**. Your battery's own protection (BMS) is
> not affected. Turn **Fail-safe** off if the stop must never be lifted; then no forced mode is ended either.

**Home Assistant stops in an orderly way** (a restart or a shutdown) while a forced mode is on: the blueprint runs
**Discharge allowed** once, so the inverter is not left in that mode while Home Assistant is down (while the car
charges: *While the car is charging*, as above). It is not run for **Stop battery**, when the action is unknown or
unavailable, or with **Fail-safe** off. It starts nothing: after the restart BattMind's own action takes over. Home
Assistant gives this step about 20 seconds, so a long delay in its steps can be cut off. It covers an orderly stop
only: after a crash or a power cut the inverter keeps its last mode until its own time limit (see the tips above)
or until Home Assistant runs again.

**Limit of the shutdown step.** The blueprint runs in restart mode. A run that starts while Home Assistant is stopping (another trigger of the blueprint, for example a change of an inverter entity that you add) can replace the shutdown run, and then sends its own action, which may be a forced mode again. Home Assistant gives no state that says it is stopping, so the blueprint can not prevent this; keep the extra triggers you add to a minimum.

The fail-safe is part of the automation. It does nothing

- while Home Assistant is down (the shutdown step above runs when Home Assistant is stopped, not while it is down)
- after one of your steps has failed: the error ends the run until the action changes or something else
  starts it again. For a step that may fail now and then (e.g. a cloud command), set `continue_on_error:
  true` on it in the YAML editor
- with the repeat off, after the automation was reloaded, edited or its blueprint updated, until the action
  changes (not while it charges from the grid with the main fuse limit: that is sent again at once)

Keep the inverter's forced modes limited in time (see the tips above) as the last line of defence.

## Your own automation

If you'd rather not use the blueprint:

```yaml
alias: BattMind - control home battery
triggers:
  - trigger: state
    entity_id: sensor.battmind_powerwall_action
    not_to: [unavailable, unknown]
actions:
  - choose:
      - conditions: "{{ trigger.to_state.state == 'grid_charging' }}"
        sequence: []  # e.g. force charging from the grid
      - conditions: "{{ trigger.to_state.state == 'force_discharge' }}"
        sequence: []  # e.g. force discharge to the grid
      - conditions: "{{ trigger.to_state.state == 'force_solar_only_charging' }}"
        sequence: []  # e.g. discharge power 0
      - conditions: "{{ trigger.to_state.state == 'blocked_solar_charge' }}"
        sequence: []  # e.g. charge power 0
    default: []  # discharge_allowed: normal operation, stop forced modes, charge/discharge power max
```

Keep `not_to` (or `from`/`to`) on the trigger: without it, it also fires when only an attribute changes,
such as `valid_until` at every calculation. This example has no [fail-safe](#fail-safe): to end a forced
mode yourself, compare the attribute `valid_until` with the time now.

## Does the battery follow the action?

BattMind can't see your automation, but it measures what the battery does. After every hour it compares the
action it published with the energy the battery charged and discharged, and shows the result in the attribute
`plan_check` of `sensor.<prefix>_powerwall_action`:

| Action | Match | Mismatch |
|---|---|---|
| Charge from grid | the battery charged more than the sun alone could have charged it | it charged less than 0.1 kWh |
| Forced discharge | it discharged more than the house used | it discharged less than 0.1 kWh |
| Solar charging only | it did not discharge (it is never required to charge: there may be no sun) | it discharged 0.1 kWh or more |
| Solar charging blocked | it did not charge | it charged 0.1 kWh or more |
| Stop battery | it neither charged nor discharged | it did either, 0.1 kWh or more |

0.1 kWh in an hour is 100 W on average. *Discharge allowed* is normal operation and is not checked.

Normal operation also charges from a solar surplus and discharges into the house. A grid charge or a forced
discharge is therefore only a match when the battery's net flow in the hour (charged minus discharged, or the
other way round) was more than that; if it did only what normal operation does, the hour is skipped, because it
doesn't show that your automation ran the action.

An hour is **skipped, never counted as a match or a mismatch**, when it can't prove anything:

- **Changed:** one action didn't hold at least three quarters of the hour (BattMind ends a grid charge when the
  planned kWh are in, and with 15-minute prices charges only in the quarters it planned).
- **Partial:** the actions are known for less than 90 % of the hour (a restart, or the first hour after a start).
- **No data:** the battery power, the consumption, an ignored consumer or, in daylight, the solar production had no
  numbers for part of the hour, or the battery level had none in the minutes before it (the level is read from the
  sensor itself). A lost sensor is never read as a battery that didn't move or as no sun.
- **Limit:** the battery was within 2 % of its highest level when the hour started (grid charging, solar charging
  blocked) or of its lowest level, the usage reserve included (forced discharge, solar charging only). On a
  battery smaller than 10 kWh the margin is larger, so there is room for the 0.1 kWh.
- **Nothing to show:** normal operation would not have moved the battery either, e.g. no consumption for
  "did not discharge", or no solar surplus for "did not charge".
- **Car:** an ignored consumer (e.g. the car, see *EV* above) used power during an hour with solar charging
  blocked. The blueprint runs *While the car is charging* then, so the hour isn't judged.
- **Main fuse:** the battery did not charge, and the [main fuse limit](main-fuse.md) left room for *Charge from grid*
  for less than three quarters of the hour (the rest it was 0 for lack of room): the automation ran *Solar charging
  only* as it should.
- **Summer time:** the hour that comes twice when the clocks go back.
- **Test:** you ran the [test of your automation](#test-your-automation) in that hour. The battery moved because of
  the test, not because of the plan.

| Attribute | Content |
|---|---|
| `days` | the days counted, today included (14) |
| `checked_hours` / `matching_hours` / `skipped_hours` | the hours of those days that were judged, that matched, and that were skipped. An hour with no action recorded or with normal operation isn't counted |
| `match_percent` | `matching_hours` of `checked_hours` in %, empty when no hour was judged yet |
| `latest_mismatches` | the three latest hours that didn't match, with the action and the kWh charged and discharged |

A low percentage means the battery didn't do what the action asked: the automation isn't connected yet, uses
the wrong entity, or the inverter ignores the command. Look at the blueprint's automation traces. The check only
observes: it never sends a command and never changes the plan. When the plan is clearly not followed, BattMind raises
a repair as well (see [Repairs](faq-troubleshooting.md#repairs)).

### The alarm for the action going on

The check above needs many hours. For the two actions that ask for a power of their own, *Charge from grid* and *Forced discharge*,
BattMind also looks at the battery power every minute, and raises a repair (and a push message, if you chose *Problems*) when the
battery has stayed under 100 W in that direction, or gone the other way, in every measurement for 15 minutes. The automation gets 5
minutes first, so the alarm comes about 20 minutes after the action began. Each action is judged on its own: a sale that works does
not end the alarm about the charging.

The alarm about an action ends when the battery has done that action for 3 minutes, with more power than normal operation explains:

- a charge: 100 W more than the sun gives
- a sale: 100 W more than the house uses, when your consumption sensor *includes battery discharging*, or an export that is 100 W more
  than the sun gives, when you use the [export stop blueprint](#the-blueprint-for-the-export-stop) with a power sensor and have one battery
- without those measurements: at least 80 % of the power asked for. A battery that sells with less than that keeps the alarm until the
  action has not failed again for 14 days

An alarm that is dropped after 14 days, or because the sensor, its sign or the supported actions were changed, sends no message that it is over.

To avoid false alarms nothing is judged, and the time begins again, when:

- the battery is within 5 percentage points of its highest level, or in a sale of its lowest level or the reserve, or at 10 % or less
- the [main fuse](main-fuse.md) leaves less than 500 W for the charge, or the action asks for less than that
- in a sale, the sun gives half of the discharging power or more (the inverter may have no room) or the solar production is unknown by day
- the automation from the blueprint is off or deleted. Without the blueprint BattMind can't see your automation, and judges only when the
  battery has followed at least one action in the check above
- the action has just changed, a [test](#test-your-automation) is running, the last calculation failed, or the grid is off
- the battery power or level has no number for more than 3 minutes, the power sensor has sent nothing for 5 minutes, or its sign is
  [in doubt](faq-troubleshooting.md#repairs)
- Home Assistant has just started

A battery that moves 100 W or more the right way is never an alarm, and neither is one whose level moves as asked. So a sale command that
does not arrive is not found while the battery covers the house, and a grid charge is not found while the sun charges the battery. A charge that is
shorter than about 20 minutes is too short to judge. The alarm only informs: it changes neither the plan nor the commands.

## Test your automation

The hourly check above waits for the plan to use an action. To find out right away whether your automation does
what each action asks, run the test: turn on **Test my automation** under *Settings* on the dashboard (the switch
`switch.<prefix>_automation_test_run`). BattMind then publishes one action after the other on
`sensor.<prefix>_powerwall_action`, measures what the battery does, and shows the result as a table under the switch
(the attribute `markdown` of `sensor.<prefix>_automation_test`). Click *Show the test result* to see it; it is open while the test runs.

<p align="center">
  <img src="images/settings-test-my-automation.png" alt="The Test my automation section with its switch, the status and Show the test result" width="380">
</p>

The table lists every step from the moment the test starts, so you can see what will be tested and how far it is:
⏳ waits, ▶️ is tested now, and a step gets its result (✅, ❌ or 🔧) when it is done. A line above the table counts
the steps that are done, and when the test ends only the results are left. The steps are tested in the order of the
table below; *Stop battery* is last.

| Step | Passes when | Needs |
|---|---|---|
| Charge from grid | the battery charges at 200 W or more than the sun alone could | a battery that is not full |
| Forced discharge | it discharges 200 W or more than the house uses | a battery above the usage reserve |
| Discharge allowed | it discharges into the house, at least half of what the house lacks or the battery can give, and not more than the house uses; after a sale it fails if the battery still sells at least half of what it sold before | the house using 300 W or more than the sun gives, the battery not discharging just before or selling (discharging 200 W or more than the house lacked from the sun, as the forced discharge of the step before does), and no car charging |
| Solar charging only | it does not discharge | the house using 300 W or more than the sun gives, and the battery discharging (200 W or more) just before |
| Solar charging blocked | it does not charge | a solar surplus of 300 W or more, no car charging, and the battery charging (200 W or more) just before |
| Stop battery | it neither charges nor discharges (under 100 W) | the battery moving (200 W or more) just before (the test moves it first, see below), and the house using 300 W or more than the sun gives, or the sun giving 300 W or more than the house uses (normal operation would then move the battery) |

A step that asks the battery to stop or to do less can only be proven by a change: the measurement taken just before
the step has to show the opposite, otherwise the step is not proven (a battery that stood still already, or that
a step before left in a forced mode, would pass without your automation doing anything). *Stop battery* is the last
step, and the steps before it leave the battery standing still, so when the battery does not move just before it (and
the step would not be skipped for another reason, such as a full battery or no house load), the test first publishes
*Forced discharge* (or *Charge from grid* when that one can't be run) until the battery moves, up to 5 minutes, and then
publishes the stop over it. A battery that does not move even then leaves *Stop battery* not tested, with the reason
that the battery stood still already. *Discharge allowed* is proven from both sides: from a battery that
still sold (after *Forced discharge*), where the sale must end and the battery must still feed the house, and from a
battery that stood still (when the step before it was skipped or did not move it). Only a battery that fed the house already leaves it not proven,
and so does a battery that still gives a little more than the house uses after the sale ended (a battery power
measured before the inverter can read a few percent above the house).

Every step passes as soon as two measurements 10 seconds apart agree, usually after a minute, and fails if the
battery has not shown it within 5 minutes. A step ends at once, without a verdict, if the battery reaches its
highest level, or its lowest level or the usage reserve, while it is forced. A step that can't prove anything right
now is skipped in seconds, before its action is published (the battery too full or too empty, no house load or solar
surplus to show it, the battery already doing what the action asks, a car charging, a sensor without a number, an
action the inverter can't run, or no steps in your automation). A whole test therefore takes from a few seconds to
about 30 minutes: about a minute for every step that works, and up to 5 minutes for every step that fails. A sensor
must have reported within the last 5 minutes (battery power, consumption, solar production), or the step is not tested. Two quiet sensors
are allowed, because many sensors only report when the value changes: a solar sensor at 0 W in the dark, and a battery
power sensor at 0 W. A battery sensor that is quiet at 0 W can show that a step did not make the battery move, but it
can't prove a stop, so the stopping steps are then not tested.

- ✅ **Worked:** the battery did what the action asks.
- ❌ **The battery did not react:** open the automation's trace and check that it ran the steps for the action and
  that the inverter took the commands. For *Discharge allowed* and *Solar charging blocked* the blueprint runs
  *While the car is charging* instead when a car is charging. *Discharge allowed* that kept selling after
  *Forced discharge* means that your steps for it do not end the forced discharge (e.g. a missing
  `stop_forcible_charge` or a forced mode that runs for a set time).
- ❌ **The battery moved the other way:** for *Charge from grid* the battery discharged, or for *Forced discharge* it
  charged, clearly more than the house load and the sun explain, in three measurements in a row, 10 seconds apart (each one the
  mean of the last 30 seconds). Two causes fit: the battery power sensor has the wrong sign (turn on *Invert power flow* in the battery's
  settings, or check the sensor), or the steps of the automation are swapped (the charge steps are in the discharge
  action, or the other way round). A short swing, such as a house load that starts or stops, is not enough for it. The step runs its full time when the battery moves the other way, and the label comes at the end only when the last measurements all showed it. A movement that was already there before the step was published is not the step's, so it is no ❌ label.

**Limit:** the battery's power sign is taken as it is. When *Home consumption* already includes the battery's charging or discharging, the house load is too high or too low by that power, so the test can call a movement normal or the other way round by mistake. Check that the house consumption sensor excludes the battery (see *The battery level forecast is wrong* in the [FAQ](faq-troubleshooting.md)).
- 🔧 **Not tested:** the step could not prove anything right now, and the reason is shown. The solar actions need
  sun and a house load: *Solar charging blocked* can only be tested while the solar production is above the house's
  use, and *Solar charging only* and *Discharge allowed* while the house uses more than the sun gives. BattMind
  decides this itself, from the measurements, so there is nothing to choose. Run the test again when the conditions
  are right. A step is not tested when the battery is too full or too empty to show it (close to its highest level,
  or to its lowest level or the usage reserve), and the result says which. A step is also not tested when the
  inverter can't run the action (*When the inverter can't run an action*), when a sensor has no number or has not
  reported lately, when the sun or the house load could explain what was seen, when the battery was already doing what the action asks, or when a car is charging (the
  blueprint then runs *While the car is charging* instead of *Discharge allowed* and *Solar charging blocked*).
- 🔧 **No steps:** your automation was made from the blueprint, and the field for the action is empty, so it does
  nothing. BattMind reads this from `automations.yaml` (the file the automation editor writes; it only reads it) by
  looking for the blueprint automation that uses this action sensor. An automation kept in a package or in YAML mode
  is not found: the result then says so and the steps are tested as usual. *Stop battery* is only sent as the
  safety stop for a battery temperature that is too high, too low or unknown (see *Stop battery* above). Without a
  temperature sensor BattMind never sends it, so the result says that no steps are needed; with a sensor it warns
  that your automation does not stop the battery.

What the test does and does not do:

- It charges the battery from the grid and discharges it to the grid for a few minutes, and it sends your
  automation the same actions the plan would. The energy it moves is counted like any other energy in the history
  of the hour, so the hour's savings figures include it, and the planner's rules active in the rest of that hour
  are credited with it. The plan and the settings are not changed.
- While a step runs, `sensor.<prefix>_current_charging_rule` shows *🧪Testing your automation: …* with the action
  of the step, also when a calculation fails during it (the error is then shown on the line below). When every step
  is done, the test ends on its own and the switch turns off.
- Nothing is tested while the battery is stopped for temperature, and the test ends at once if it becomes so.
  The temperature stop is a safety that the test never overrides.
- Turning the switch off stops the test, and BattMind's own action is published again. A test is never resumed:
  if Home Assistant restarts or BattMind is reloaded in the middle of one, BattMind publishes the plan's action
  when it starts again, and your automation sends it then (the blueprint does so when its repeat interval is on).
- The hours of a test are shown as skipped in the check above, with the reason *Test*.
- The result of the last finished test is kept over a restart.

## Hold the battery for another consumer

Another integration can ask BattMind to keep the battery from discharging for a few minutes, for example an electric heater
that runs on cheap grid power while the house battery must not feed it. The action is `battmind.hold_battery`:

| Field | Meaning |
|---|---|
| `config_entry_id` | the home battery entry of BattMind (required) |
| `minutes` | 0 to 60 (required); 0 releases the hold of this source |
| `source` | who asks, for example `degree_dealer.living_room` (required). Every source holds on its own; asking again replaces its time |

```yaml
action: battmind.hold_battery
data:
  config_entry_id: <the entry id of the home battery>
  minutes: 10
  source: degree_dealer.living_room
```

While it is held, the action sensor shows `force_solar_only_charging` instead of `discharge_allowed`: the battery charges
from the sun and does not discharge. The plan is not changed, and the rule of the sensor says the battery is held for
another consumer. The sensor's attributes `held_by` and `held_until` are set while a hold changes the action.

The answer has three keys:

- `held`: whether the battery does not discharge now, because of the hold or anyway (for example while it charges from the grid).
- `until`: the time the source's hold ends while it is held, else nothing.
- `reason`: nothing while it is held. Otherwise why it is not: `planned_sale` (the plan sells now, which is never held),
  `old_energy` (the rule for old energy needs this hour's discharge), `blocked_solar_charge` (the plan blocks solar charging
  and the battery feeds the house at full power), `not_supported` (the inverter can not run solar charging only, see
  [unsupported actions](#when-the-inverter-cant-run-an-action)), `automation_test` (the test of your automation holds the
  action), `not_running` (BattMind has not calculated a plan since it started, or the calculation keeps failing and no hold is taken) and `released` (no hold is on).

Holds are checked when they are asked for, when the first one ends and in every plan, so a hold takes effect at once
and ends at its time, without a new calculation for each renewal. A hold ends by itself after its minutes, so a caller that
stops asking can not keep the battery held. A hold is not kept over a restart or a reload of BattMind. Two failed
calculations in a row end the holds, like the other forced modes (see [fail-safe](#fail-safe)). A temperature stop is not
changed. The hours of a hold are not judged by the [plan check](#does-the-battery-follow-the-action).

## Choose the hours to charge in

`battmind.choose_hours` does the same as [Choose an hour](rules/charging.md#-choose-an-hour) on the dashboard, for up to 24 hours at a
time. Every user may call it, like `hold_battery` and `enforce_planning`. It is not one of the [AI tools](ai-tools.md).

| Field | Meaning |
|---|---|
| `choice` | `charge` (charge from the grid whatever the price), `no_charge` (nothing from the grid) or `automatic` (the plan decides; takes a choice away). Required |
| `start` | the first hour in local time; minutes are ignored. Without it, `automatic` takes every choice away |
| `hours` | how many hours in a row, 1 to 24 (default 1) |
| `config_entry_id` | the home battery entry; only needed with more than one battery |

```yaml
action: battmind.choose_hours
data:
  choice: "no_charge"
  start: "2026-10-24 18:00:00"
  hours: 2
response_variable: answer
```

The plan is made again before the action answers. The answer has `choices`: every hour that is chosen now, each with `start`,
`choice`, `result`, `kwh` (planned from the grid), `price_known` and `text` (the line of the overview). `result` is one of:

- `charges`: it charges from the grid.
- `battery_full`: the battery is full by then, so nothing is charged. `sun`: the sun fills it.
- `main_fuse`, `temperature`: only for the hour going on, while the main fuse has no room for the charge, or the battery is stopped by
  its temperature (or the temperature is not known).
- `not_supported`: the battery [can't charge from the grid](#when-the-inverter-cant-run-an-action).
- `no_charge`: nothing is charged from the grid. `storm`: it charges anyway, for a storm warning.
- `waiting`: the second of the two hours in the autumn, planned when the first is over.
- nothing: the plan could not be made again.

When the choice is stored but the plan can't be calculated, the action gives an error that says so. The choice counts all the same: the
attribute `choices` of `select.<prefix>_chosen_hour` shows it, and the next calculation, or the same call again, makes the plan.

Only hours of the plan can be chosen, and all of them or none are taken: an hour that is over or after the end of the plan gives an
error. The [main fuse](main-fuse.md) and the battery's own limits always hold, so an hour can give less than planned.

## Values for other consumers

BattMind publishes four values for your own automations of other consumers, such as a heat pump, a water heater or a
pool pump. BattMind never switches them itself. The settings are under *Settings → Power for other consumers* on the
dashboard.

| Entity | Content |
|---|---|
| `binary_sensor.<prefix>_cheap_now` | on in the cheapest hours of today, and of tomorrow once its prices are known |
| `binary_sensor.<prefix>_expensive_now` | on in the most expensive hours of today, and of tomorrow once its prices are known |
| ↳ `hours`, `known_until` | the chosen hours (their start), and until when the prices are known. The entity follows the clock itself: it changes at the hour without a new calculation, and after `known_until` it is off |
| ↳ `price`, `threshold`, `rank`, `periods_today` | the buy price of this hour with the refund, the price an hour must be at or under (cheap) or at or over (expensive) to be chosen, this hour's place in that order, and the number of hours today with a price (23 when the clocks go forward, or while the last hour is not known) |
| ↳ `next_change`, `source`, `reason`, `hours_per_day` | when the state changes next, where the price of now comes from, why nothing is chosen (`off`, `no_prices`, `no_real_prices`, `expired`, `error`), and the number of hours a day that was used |
| `number.<prefix>_price_hours_per_day` | how many hours a day count as cheap and as expensive (default 3, at most 11; 0 turns both off) |
| `sensor.<prefix>_price_now` | what a kWh the house uses now costs (currency per kWh; no long-term statistics, as the currency text follows the language) |
| ↳ `grid_share`, `solar_share`, `battery_share` | the share (%) of the house consumption the grid, the sun and the home battery cover |
| ↳ `buy_price`, `sell_price`, `battery_price` | the buy price with the refund, what the sun could have been sold for, and the price of the energy in the battery with loss and wear (the last two only when they count) |
| ↳ `house_kw`, `solar_kw`, `source` | the house consumption and the solar production the shares are of, and where the prices come from (the provider, `database` for a sell price from the price history) |
| `sensor.<prefix>_flexible_surplus` | kW of sun a consumer can take now without buying power. Negative when the house or the battery already takes more than the sun gives |
| ↳ `solar_kw`, `house_kw`, `own_meter_chargers_kw`, `battery_reserved_kw`, `battery_first` | what it is made of |
| `switch.<prefix>_surplus_battery_first` | on (default): the home battery takes what it can charge before the surplus is offered |
| ↳ `valid_until`, `reason` (both sensors) | until when the value counts, and why there is none (`house_unavailable`, `battery_unavailable`, `charger_unavailable`, `no_solar`, `no_prices`, `no_buy_price`, `no_sell_price`, `error`) |

**Cheap and expensive hours.** The hours are chosen per day on the hourly average of the buy price with the refund, so
prices per 15 minutes give whole hours. Only real prices count: without the real price of every hour of today both are
off, never on a forecast or a price from the price database. A day that had all its real prices is remembered for the
rest of the day, so a provider that drops today's first hour once it is over does not turn them off (not over a restart).
A provider whose day ends at 23:00 local time, like Octopus Energy, gives the last hour of a day with the next day's
prices: until then the hours are chosen among the 23 that are known, and the choice can change when the last hour comes.
The cheap hours are taken from the start of the order by price and the expensive
ones from its end, with equal prices the earlier hour counted as the cheaper: an hour is never both (at most 11 of each,
and the shortest day has 23 hours).

**Price now.** Like the kWh price of Cable Juice Planner: the share the sun covers at what it could have been sold for,
the share the home battery covers at the price of the energy in it, and the rest at the buy price with the refund. The
shares are of the whole house consumption, every consumer included, so a consumer that starts moves the price towards
the buy price instead of making it jump. With no consumption it is the price of the next kWh: the sun's when there is a
surplus, else the buy price.

**Solar surplus.** The solar production minus the house consumption with every consumer in it (also a car, chargers on
their own meter and the consumers the consumption forecast ignores), minus, with *Home battery first in the solar
surplus* on, what the battery can charge now. Nothing is kept back for the battery when it is at its max. level or the
action sent to the inverter does not let it take the sun (`battery_stopped`, `blocked_solar_charge`, `force_discharge`).
The battery's discharging is never a surplus. A charger on its own meter counts with the power it shows, also when it has
stopped reporting. When the car and a consumer share the sun, the one that starts first gets it: the other
sees a smaller surplus. Make your own automation if you want another order.

**When values are missing.** The price and the surplus are averages of the last planning interval (the raw readings,
not the hourly statistics) and are calculated with the plan. A sensor without a reading, or a price that is not there, gives no value (unknown, with `reason`), never
a guess: the sun is never free for lack of a sell price. Only the solar sensor is different: many inverters are
unavailable when there is no sun, so a solar sensor without a number counts as 0 W (the price goes to the buy price, the
surplus gets smaller). A value counts for three planning intervals (at least 15
minutes); after that the entity is unavailable until a new calculation, so a calculation that fails never leaves an old
value standing.

### Blueprints for other consumers

Two blueprints for consumers are installed with the integration (*Settings → Automations & scenes → Blueprints*). Both check
every 5 minutes and only switch when something has to change; their minimum times count from the last time the
automation switched, so they also hold over a restart. While their optional *Allowed* entity is off (not when it is
unavailable), they leave the consumer alone, so you can switch it yourself. A relay or consumer that is unavailable is
not switched.

**BattMind - relay by price** switches a relay by the cheap and expensive hours, e.g. the potential-free input of a heat
pump:

| Control | The relay |
|---|---|
| Closed when expensive | closed in the expensive hours, only when they last at least *Shortest closing* (default 45 min), at most *Longest closing* (3 h) and then open at least *Shortest rest* (1 h). Never closed below *Coldest outdoor temperature* (−15 °C) or when the optional outdoor sensor has no number |
| Pulse when cheap | a short pulse (2 s) at the first check in the cheap hours that is allowed: at most *Pulses per day* (one in each part of the day) and *Hours between pulses* apart |
| SG Ready | two relays: relay 1 (blocked) in the expensive hours with the limits above, relay 2 (boost) in the cheap hours, else both open. They are never closed together: a relay only closes while both have a state and the other reads off within *Wait for a relay* (30 s), else nothing is closed. A closed relay is opened when it should, also when the other is unavailable |

Opening is never held back: in the cold, after the longest closing and when BattMind's hours are unavailable (BattMind
not running), the relay opens so the heat pump runs normally. An end of the expensive hours that is not known
(`next_change`) counts as too short to close. Relay 1's closing counts from the earlier of the automation's last switch
and the relay's own last change, so switching the boost relay does not extend it; the rest counts from when relay 1
opened, also when something else opened it. A relay closed by hand in the expensive hours counts as closed by the
automation. After a restart in SG Ready, a switch of relay 2 after relay 1 closed can make relay 1's closing count from
that later switch. SG Ready checks *Allowed* and the hours again after waiting for the other relay. An outdoor sensor in
°F is converted.

**BattMind - switch a consumer on solar surplus** turns a switch, an input boolean or a climate entity on when *Solar
surplus for other consumers* is at least *Turn on at* (about the consumer's power) and off when it is at or below
*Turn off at* (default 0 kW: as soon as it would take power from the grid). Minimum times on (10 min) and off (5 min),
an optional time window (also over midnight; the consumer is turned off at its end) and, optionally, also on in the
cheap hours. Without a surplus number (also without solar panels) the consumer is not turned on, except in the cheap
hours, and is turned off after its minimum time on, so it never runs on bought power for lack of a reading. Several consumers on the
same surplus each see what is left after the ones already on, from BattMind's next calculation: give them rising *Turn on
at* values, so with a slowly growing surplus the most important one starts first. A sudden jump can start several at
once; the minimum times keep them from switching back and forth.

## Export stop at negative sell prices

When the sell price of the period going on is below zero, every kWh you send to the grid costs you money. BattMind can
tell your own automation to stop the export for that period. BattMind never controls the inverter itself: it publishes a
binary sensor, and the blueprint **BattMind - export stop at negative sell prices** (*Settings → Automations & scenes →
Blueprints*) runs the actions you choose, e.g. an export limit of 0 W on the inverter, and your restore actions when the
stop ends. The switch is on by default, but nothing is stopped on the inverter until the blueprint or an automation of your own acts on the sensor. The settings are under *Settings → Export stop*
on the dashboard.

| Entity | Content |
|---|---|
| `switch.<prefix>_export_stop_enabled` | *Stop export at negative sell prices*: turns the export stop on (default on) |
| `number.<prefix>_export_stop_threshold` | *Stop export when the sell price is below*: the stop starts when the sell price is **below** this (default 0, so a price of exactly 0 does not stop). Your own amount in the price currency per kWh: it is not scaled with the price scale |
| `binary_sensor.<prefix>_export_stop` | *Stop export now*: on while the export should be stopped |
| ↳ `reason`, `sell_price`, `threshold` | why it is on or off, the real sell price of the period (empty when there is none) and the threshold used |
| ↳ `period_end`, `valid_until` | when the price period ends (the sensor is off from then until a new calculation has judged the next one) and until when the value counts (after it the sensor is unavailable) |

**When it is on.** Only when the switch is on and the sell price of the price period going on (15 minutes or an hour, as
your provider gives it) is a **real published price**, a number, and below the threshold. A forecast, a price from the
price database, an offline price, a missing price or one that is not a number never turns it on (`no_real_price`,
`no_prices`). The reason is the first that holds: `off` (the switch), `fixed_price`, `force_discharge`, `no_prices`,
`no_real_price`, `price_ok`, `stopping` (on), `error`, and `expired` when the period is over and no
calculation has judged the next one yet.

- **A fixed solar sell price** (the setup option for a settlement) is never stopped: there a negative hourly price makes a
  sold kWh worth *more*.
- **The plan's own sale goes first:** while the battery sells on purpose (`force_discharge`) the sensor is off.
- **No limit on the number of stops:** every price period below the threshold is stopped, however many that is in a day. If
  the price swings around the threshold, the sensor follows it period by period, so let your own automation or actions
  decide how often they may act.
- **The value cannot go stale:** the sensor turns off by itself at the end of the price period and is unavailable after
  `valid_until` (three planning intervals, at least 15 minutes), so a calculation that fails or comes late never leaves an
  old *on* standing. After a restart it is unavailable until the first calculation. The plan is calculated at the start of price
  periods too, so a new period is judged within a minute or so.
- **The sun that was cut is not a measurement:** hours in which the export stop was on are left out of the solar history and
  of the [solar forecast correction](how-it-works.md#solar-forecast), whatever the setup option *The system limits export*
  says.
- **The plan does not count on the stop (yet).** It still counts on selling the surplus at the price of the period, so it
  may expect income or cost that the stop removes. The plan is not changed by this sensor.

### The blueprint for the export stop

**BattMind - export stop at negative sell prices** runs your *Stop actions* when the sensor turns on and your *Restore
actions* when it turns off. The actions are your own, and can run many times, so make them set a state (an export limit,
a switch), never toggle it.

| When | What runs |
|---|---|
| The sensor turns on | *Stop actions* (again each time it turns on again) |
| The sensor is still on | *Stop actions* again every *Repeat the stop* minutes (default 5); with an *Export power* sensor only while it still shows an export |
| The sensor has been off for *Wait before restoring* (default 120 s) | *Restore actions* |
| The sensor becomes unavailable or unknown | *Restore actions* at once |
| Home Assistant starts, or automations are reloaded | *Restore actions* when the sensor is not on, *Stop actions* when it is on |

In a stop of several price periods in a row the sensor is off for a few seconds at each change of period, until BattMind
has judged the next one. That is why the restore waits *Wait before restoring*: the stop actions run again when the sensor
turns on again, and the restore actions do not run in between.

**Good to know.** The stop and restore actions are your own writes to the inverter: with the repeat (every 5 minutes), a
stop at every change of period and a restore whenever automations are reloaded, they can be many, and some inverters keep
a setting in memory that wears. Make them set the same state every time. If another automation of yours writes the same
export limit (e.g. your battery control), it can undo the stop between two repeats. Do not switch the solar inverter off:
that also stops what the house uses from the sun and what the battery charges from it. Disabling the sensor or the
automation while a stop is on leaves the export stopped: run your restore actions by hand. The sensor says what BattMind
decided, not what the inverter did: with the switch on and no automation, or in the minute the stop takes to start or end,
the sun may still be sold or cut, and those hours are left out of the solar learning only by BattMind's decision.

*Export power* is optional: while it reads no more than *Export that counts as stopped* (default 50 W) the stop actions
are not repeated; without a number from it they are. Choose whether exporting reads as a positive or a negative number;
W and kW are read from the sensor's unit. The blueprint's fail-safe is the restore on *unavailable*: when BattMind does
not run or does not calculate, the export is restored rather than left stopped. A restore that fails (the inverter does
not answer) is not tried again by the blueprint.

**The export stop does not work (repair).** When the blueprint has an *Export power* sensor, BattMind reads the same two states as the blueprint: while the export stop sensor is on, the export must stay above *Export that counts as stopped* for 15 minutes in a row. Then the repair *The export stop does not work* is shown under *Settings → Repairs*, with the power sensor and the limit. It is information only: BattMind does not change the inverter, and the stop may be fine while the meter shows a delayed or wrong reading. The repair is not raised without the blueprint or without an *Export power* sensor, and it disappears by itself when the export is at or below the limit for 15 minutes while the stop is on. The export at or below the limit only proves the stop when the sun could give more than the limit (BattMind reads the solar production sensor); at night or in a dull hour the repair is not deleted. Without a solar production sensor this check is left out. The stop is switched off for seconds at each change of price period, and at hourly prices too: a stop that is off for up to 3 minutes keeps the timing, and while it is off no conclusion is drawn. Any other state of the stop sensor (unavailable, unknown), or an export that is unknown, is no conclusion either, and the same rule applies: a gap of more than 3 minutes starts the 15 minutes again. After a restart the 15 minutes start again.


## Start an appliance now or wait

Advice for an appliance you start yourself, such as a washing machine or a dishwasher. Set the three numbers under *Settings → Start
an appliance now or wait* on the dashboard. The sentence is shown there and on the overview, e.g. *Start now: the battery covers it.* or
*Wait until 13:00 and save 2.10 kr: the solar surplus covers it.* BattMind only advises: it switches nothing, and the plan is the same as
without it. (An appliance BattMind should start itself is a [flexible load](flexible-load.md).)

| Entity | Content |
|---|---|
| `number.<prefix>_appliance_run_hours` | how long a run lasts, 0.25 to 24 hours (default 2) |
| `number.<prefix>_appliance_energy` | the energy of a run, up to 50 kWh. 0 (the default) is no advice: BattMind never guesses it, so look it up or measure it |
| `number.<prefix>_appliance_within_hours` | how many hours from now the run has to be finished, 1 to 48 (default 24) |
| `sensor.<prefix>_appliance_advice` | `start_now`, `wait` or `no_advice` |
| ↳ `text` | the sentence, in the language of BattMind |
| ↳ `best_start`, `best_finish`, `finish_if_started_now` | the advised run, and when a run started now is finished |
| ↳ `cost_now`, `cost_then`, `saving`, `currency` | what the run costs started now and at the advised time, and the difference |
| ↳ `solar_kwh`, `battery_kwh`, `grid_kwh` | where the energy of the advised run comes from |
| ↳ `battery_charges_from_grid` | the plan charges the battery from the grid in an hour of the advised run: both are on the main fuse |
| ↳ `uses_forecast_prices` | a forecast price is part of one of the two costs |
| ↳ `all_starts_compared`, `compared_until` | false when a later start was left out (prices or the solar forecast are missing, or the battery is kept for something else), and the latest finish that was compared |
| ↳ `run_hours`, `energy_kwh`, `within_hours` | the settings the advice is for |
| ↳ `reason`, `valid_until` | why there is no advice, and until when the advice counts: after it the entity is unavailable until a new calculation |

**What a run costs.** BattMind follows its plan with the extra use and without it, and the difference is the cost. Solar surplus that
would have been sold costs its sell value. Solar surplus that would have charged the battery, and energy from the battery, cost what they
are worth to the plan later, with losses and wear: energy from the battery is never free. The rest is bought at the buy price of its own price period. The
charge and discharge power, the lowest level and the hours that hold the battery are those of the plan. Until the run is over the battery does
what the plan says, as BattMind does not know that you start the appliance; after it the plan goes on from the level the run has left. When
the [rules](how-it-works.md#when-the-rules-control-the-battery) control the battery, their actions stay as they are. The energy is counted evenly over the run. Sun that
would have been exported at a negative sell price earns the run nothing while the [export stop](#export-stop-at-negative-sell-prices) is on.

**The main fuse is not looked at.** A run on top of a battery that charges from the grid, a car or other big appliances adds up on the
[main fuse](main-fuse.md): see to it yourself that it can take it. When the plan charges the battery from the grid in the advised run, the
sentence says so.

**When it says start now.** Also when waiting saves less than 0.25 Danish kroner, converted to your currency with the same factor as
BattMind's other small limits (about 0.03 euro). Starts within 0.05 kroner of the cheapest count as equal, and the first of them is advised.

**No advice.** Nothing is guessed in favour of a start. `reason` is one of `not_set` (the energy is 0), `calculation_failed`, `error`, `no_plan`, `plan_old` (the plan is from
another hour), `no_prices`, `no_real_prices` (the price of now is not a real one), `no_sell_price` (the run takes sun nobody knows the
sell price of), `no_level` (the battery level is unknown), `no_solar_forecast` (an hour of daylight without a solar forecast or history, in
the run or later while the battery still has less because of it), `solar_not_planned` (the same, because solar charging is off and the
plan does not count the sun), `clock_change` (a run over the
hour the clock goes back, which the plan has only once), `window_too_short` and `invalid_run`. Nor is there advice while the battery does
something else than the plan: `battery_stopped` (its temperature), `battery_held` ([held for another consumer](#hold-the-battery-for-another-consumer)),
`automation_test`, `battery_not_following` (one of the [problems](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention) that say that the battery does not follow the plan, that its
automation is off or that the main fuse can't be measured) and `grid_off`; while BattMind is `learning` the consumption; and when the run takes
energy the battery is kept for (`battery_reserved`: a storm warning, a battery level target or a full charge). A later start with such a gap
is left out, and the sentence says so. A problem you have chosen to ignore under *Repairs* does not stop the advice: it then counts on a battery
that follows the plan.

## Cheapest start time for a run (read only)

The action **Cheapest start time** (`battmind.cheapest_start`) finds when a run of some hours is cheapest in the buy
prices of the plan, and compares it with starting now. It is the same answer as the AI tool `battmind_cheapest_start`. It
changes nothing, and it answers with a response, so use it with `response_variable` in an automation or in a script.

| Field | What it does |
|---|---|
| `run_hours` (required) | How many hours the run lasts, 0.25 to 24 |
| `energy_kwh` (optional) | The energy of the run, 0.1 to 50 kWh. With it the answer also has the real cost |
| `within_hours` (optional) | The run must finish within this many hours from now, 0.25 to 168 |
| `latest_finish` (optional) | The run must finish before this date and time |
| `config_entry_id` (optional) | The battery to ask. Leave it out for all batteries |

Give `within_hours` or `latest_finish`, not both. Only the prices the plan knows are used: a run that would end after the
known prices is not placed, and the answer says why (`prices_not_known_far_enough`). Each battery answers with `available`,
and when it is available with `start`, `finish`, `cost_for_1_kw`, `started_now` (the same run starting now) and
`saving_for_1_kw_vs_now`. `uses_forecast_prices` says whether a forecast price is in the run.

These figures count the buy price only. With `energy_kwh` each battery also has `real_cost`, what the run really costs with the solar
surplus and the home battery (calculated as in [start an appliance now or wait](#start-an-appliance-now-or-wait)): `available`, `advice`
(`start_now` or `wait`), `start`, `finish`, `cost`, `cost_started_now`, `saving`, `solar_kwh`, `battery_kwh`, `grid_kwh`, `battery_charges_from_grid`,
`uses_forecast_prices`, `all_starts_compared` and `compared_until`, or the `reason` there is none. Its start can be another than the cheapest buy price's. Without a
latest finish it looks as far as the plan goes. It prices at most 400 start times: every one of the first about two days with 15-minute prices
(one day when the run is not a whole number of price periods), and after that starts spread evenly up to the end (`all_starts_compared` is then false). Without `energy_kwh` the answer is as it always was.

```yaml
action: battmind.cheapest_start
data:
  run_hours: 2.5
  within_hours: 12
response_variable: cheap
```

A notification with the answer, in an automation:

```yaml
- action: notify.mobile_app_phone
  data:
    message: >-
      {% set b = cheap.batteries[0] %}
      {% if b.available %}Start the dishwasher at {{ b.start }}, {{ b.saving_for_1_kw_vs_now }} per kW cheaper than now.{% else %}No cheap start found ({{ b.reason }}).{% endif %}
```

## Sensors and attributes

| Entity | Content |
|---|---|
| `sensor.<prefix>_powerwall_action` | the action now |
| ↳ `updated`, `valid_until` | when the action was last calculated, and until when it counts (see [Fail-safe](#fail-safe)) |
| ↳ `held_by`, `held_until` | while a hold of another consumer changes the action: the sources that hold the battery and until when (see [hold the battery](#hold-the-battery-for-another-consumer)); otherwise empty |
| ↳ `battery_level_flow` | the forecast battery level per hour |
| ↳ `price_check` | the self test of the price providers on their own prices, per provider (see [getting started](getting-started.md#prices)); it only reports |
| ↳ `solar_check` | what the solar forecast delivers: the source, and per day the hours with a value and their kWh (see [getting started](getting-started.md#solar-panels-and-weather-optional)); only with a forecast, it only reports |
| ↳ `price_chart` | the buy and sell prices the plan is made on, per price period for 7 days (`time`, `buy`, `sell`, `forecast`), real and forecast in one list: what the price chart of the dashboard draws |
| ↳ `charge_timestamps`, `force_discharge_timestamps`, `discharge_timestamps`, `blocked_solar_charge_timestamps`, `force_solar_only_charging_timestamps`, `force_powerwall_max_hours_old_discharge_timestamps` | the planned hours per action (charges and sales: their price periods, every 15 minutes with 15-minute prices), for your own automations or charts |
| ↳ `charge_periods`, `force_discharge_periods` | each planned charge and sale with the end of its own price period (`start`, `end`): a quarter on 15-minute prices, an hour on hourly prices. The price chart marks them |
| ↳ `hour_cost_prediction_ema` / `_trend` / `_avg` | the forecast consumption per hour (and `sum_*` accumulated) |
| ↳ `hour_cost_prediction_correction_factor` | the factor of the last 48 hours the forecast consumption is multiplied by (1.0 = no correction, kept between 0.5 and 3.0) |
| ↳ `optimizer_shadow_summary` | totals of the [optimised plan, the rule plan and self consumption](rules/optimizer.md#comparing-the-two), and the profit requirements steering each of them (`requirements`, a steering figure, not money); with a solar production sensor and *Solar charging* on also `without_all`, the plan's bill without solar panels and battery (the house's expected use bought from the grid; `estimated` counts the hours set to the average of the others) |
| ↳ `stored_kwh_value` | what one kWh in the battery is worth to the plan now ([how it works](how-it-works.md#what-a-kwh-in-the-battery-is-worth-now)): `value` (per kWh, after the discharging loss and the wear; `null`: not known), `cost` (what the same kWh has cost with the charging loss; `null`: not known) and `reason`, why the value is not known: `empty` (less than `kwh` to use), `no_prices`, `no_level`, `rules` (the optimiser does not control the battery), `end` (not used before the plan ends) or `unknown` (also after a calculation that failed). `kwh` is the amount it is worked out for: 1, or 2 % of a battery over 50 kWh |
| ↳ `plan_check` | whether the battery did what the action asked, hour by hour: [see above](#does-the-battery-follow-the-action) |
| ↳ `holiday_check` | whether the house seems to be in use while the [holiday mode](how-it-works.md#holiday-mode) is on: `found` (`true`: home again, `false`: the use is low or no holiday is on, `null`: cannot tell yet), `kind` (`level`: the use was low and has risen, `normal`: it was never clearly low), `since` (the start of the holiday), `changed` (the first hour of the rise), `level` (the lowest day as a part of the normal forecast), and `recent` (the last 24 hours) and `up` (the hours of them clearly above the holiday's own use) as they were when it was found |
| ↳ `solar_correction` | only with the switch *Correct the solar forecast with measured production* on (empty again after it is turned off): the `factor` the forecast is multiplied by (1.0 with too little data: `status` `too_little`), whether it was capped (`capped`), the `days` and `hours` of the 14 days it is made from with their forecast and measured kWh, the `recent` figures of the last 4 days (`factor`, `status`, `capped`, `days`, `hours` and kWh; the 14 day `factor` is the one the recent factor is compared with, and the top-level `capped` belongs to the factor in use) and which of the two the factor comes from (`basis`: `recent` when the last days gave clearly less, under 90 % of the 14 day factor, else `long`), and how many hours were left out for each reason (`excluded`: `gap`, a lost solar sensor; with the setup option *The system limits export* also `full`, `blocked` and `unknown`); see [how it works](how-it-works.md#solar-forecast) |
| ↳ `solar_caution` | only with the switch *Be cautious with the solar forecast* on (empty again after it is turned off): per day with a forecast surplus (`days`) the `date`, the surplus without the caution (`normal_kwh`) and what the plan counts on (`kwh`), both after a period of extra consumption, for today only the hours that are left; `full_hours`, how many hours ahead the whole deduction counts; and the same as `text`; see [how it works](how-it-works.md#be-cautious-with-the-solar-forecast) |
| ↳ `usage_reserve` | only with the switch *Larger reserve when the forecast is often off* on (empty again after it is turned off): the reserve the plan keeps (`level`, %), the extra part (`extra_percent`), how far the forecast was off (`buffer_percent`, and `buffer_from`: `measured`, `measured_before_holiday` or `default`), the house use it covers (`need_kwh` over `hours`, and `complete`: false when an hour has no forecast, so it is at least this much); see [selling](rules/selling.md#profit-requirements) |
| ↳ `level_target` | only with the switch *Battery level target* on (empty again after it is turned off): the wanted `percent`, the `level` the plan aims at (at most the highest level), the `time`, `no_effect` (why it changes nothing: `minimum`, `no_time` or `null`), `targets` (per day `at`, `expected_percent` and `reached`), `waiting_for_prices` (the first day without a real price), `extra_cost` (what it costs extra until `until`, in the price currency, never below 0; `null`: not known) and `met_without` (the plan has the level by itself); see [battery level target](rules/charging.md#-battery-level-target) |
| ↳ `grid_hours` | only with *Quiet hours* on or an hour chosen (empty again after it): `quiet_hours` as they count (`22:00-07:00`), `used_quiet_hours` (the closed hours the plan charges in all the same, each with `hour` and `for`: `storm` or `target`), `missed_targets` (the battery level targets the closed hours keep the battery from: `at`, `expected_percent`, `percent`) and `chosen`, the chosen hours as in the answer of [`choose_hours`](#choose-the-hours-to-charge-in) |
| `sensor.<prefix>_automation_test` | the status of the [test of your automation](#test-your-automation) (idle, running, done, stopped, failed); the result is in `markdown` and `steps`; while the test runs `plan` lists every step and `current` the one that is measured now |
| `switch.<prefix>_automation_test_run` | on while the test runs; turn it on to run the test and off to stop it |
| `sensor.<prefix>_current_charging_rule` | why, as text. The attributes `worker_thread` and `calculation_seconds` show where and how fast the plan was calculated |
| `sensor.<prefix>_battery_level_needed` | the battery level needed until the next charge (%), with the forecast in `battery_level_flow_prediction` |

<!-- {% endraw %} -->
