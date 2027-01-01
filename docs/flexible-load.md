# Flexible load

A flexible load is a consumer that has to run a number of hours a day, but not at a fixed time: a pool pump, a
water heater, a washing machine. BattMind picks the cheapest part of a time window you choose, and turns a binary
sensor on while the load should run. **BattMind never switches the load itself**: your own automation follows the
binary sensor and turns the device on and off.

Each load is a BattMind entry of its own, with its own device and entities. It uses the electricity prices of one of
your BattMind home batteries, so a home battery must be set up first.

## Set it up

1. *Settings → Devices & services → Add integration → BattMind*. The first page is a menu: choose
   **Flexible load (pool pump, water heater …)**. The choice is only there once a home battery exists.
2. Fill in the page (see the fields below) and submit. The device is called after the name, e.g. *BattMind – Pool
   pump*.
3. Make the automation that switches the device (see [Use it in an automation](#use-it-in-an-automation)).

Change the settings later under the entry's own **Configure**. The entity prefix stays; the entry reloads when you
save, and the plan is made again.

## The fields

| Field | What it does |
|---|---|
| Entity prefix | starts the entity ids of the load, e.g. `pool_pump` gives `binary_sensor.pool_pump_run_now`. It cannot be another BattMind entry's prefix, and it cannot be changed later |
| Name | the name of the device, e.g. *Pool pump* |
| Prices from | the home battery whose prices are used. Only its published prices count, with its *Refund* taken off (see [Prices](#how-the-plan-is-made)) |
| Run time per window | how long the load must run in each window: 0.25 to 24 hours, in steps of 0.25 |
| Window start / Window end | the daily window the hours must lie in. An end before the start crosses midnight (22:00 to 06:00 is one night). The same start and end is the whole day, from that time to the same time the next day |
| Minimum run time | a run lasts at least this long once it has started (0 to 720 minutes, 0 = no minimum). It protects a device that must not start and stop often |
| In one go | all the hours in one block: one start per window |
| Most starts per window | at most this many runs per window (0 to 10, 0 = no limit). Ignored with *In one go* |
| Power (kW, optional) | the power of the load, e.g. `1.5`: more than 0 and at most 100 kW. Leave it empty when it is not known; 0 is not accepted. It only adds the planned cost and energy sensors (see [Cost and energy](#cost-and-energy)) and does not change the plan. [Under the main fuse](#under-the-main-fuse) needs it too |
| Wait for room under the main fuse | off by default. On: *Run now* turns on only while the phase sensors show room for the load, and a load that runs is paused when the fuse is overloaded (see [Under the main fuse](#under-the-main-fuse)). Needs the power and the phases |
| The load is on | three phases (the same current on each), or the one phase the load is on. Only used under the main fuse |
| May be paused when the main fuse is overloaded | on by default. Your automation must turn the device off when *Run now* goes off, or a pause protects nothing. Off for a device that must not be interrupted, e.g. a washing machine: **a run that has started is then not stopped by an overload**. Choose a *Running sensor* for it: otherwise a restart can interrupt the run |
| Running sensor (optional) | a switch, binary sensor, input boolean or light that is on while the load really runs. The time it is on counts as run time. Without it, the time the binary sensor *Run now* is on counts |

The page refuses a window that is shorter than the run time. With *Wait for room under the main fuse* on, it also refuses a
missing power or phase, and a load that could never start: one that needs more current than the main fuse less its margin,
even with nothing else on.

## How the plan is made

- **Prices.** Only the real, published buy prices of the chosen home battery are used, with its *Refund* taken off,
  on the same price interval as the battery (15 minutes when the price integration gives prices per 15 minutes). A
  price forecast or a price from BattMind's price history is never used.
- **The cheapest time.** The plan takes the cheapest periods of the window that together give the run time that is
  still needed, with the minimum run time, *In one go* and the most starts as rules. It plans whole price periods, so
  it can run up to one period longer than needed (more only when the minimum run time asks for it). Of equally cheap
  plans the shorter, then the earlier one wins. A negative price is a price like any other: the load does not run
  longer because power is free or paid for.
- **Prices that are not known yet.** A period without a price is never guessed and never counts as cheap. While part
  of the window has no price yet (tomorrow's prices usually come in the afternoon), BattMind only plans the part that
  has to lie in the periods with a known price whatever the missing prices turn out to be: status `prices_pending`.
  Often that is nothing yet, and the load waits for the prices. When the rest of the prices come, the plan is made
  again.
- **Run time already used.** The time the load has run in the window counts, so after a run in the evening only the
  rest is planned. A run that has started goes on until the minimum run time is reached, also when the run time is
  already covered or the next price is not known yet.
- **Very large settings.** The search for the cheapest plan grows quickly with a fine price grid (e.g. 5 minutes), a
  long run time, a long minimum run time and many starts. Over a fixed size BattMind plans on groups of neighbouring
  price periods instead of each period, and `resolution_minutes` shows the group length: the price period times 2, 4,
  8 and so on (e.g. 30 or 60 minutes on a grid of 15). The plan is still correct and follows every rule above, but it
  is less fine-grained: runs start and end only at the edges of a group, so a run can be up to one group longer than
  needed, and the price differences inside a group are not used. The group length is chosen for the whole window from
  its prices and your settings, so it does not change while the window goes on; late in the window it can therefore
  be coarser than strictly needed. With ordinary settings the attribute is empty. If the prices have so many gaps that
  even that is not enough, time without a price is planned together with priced time and the plan waits with the
  reason `work_budget` (see [Troubleshooting](#troubleshooting)).
- **A window that crosses midnight** belongs to the day it starts: 22:00 to 06:00 is one window, with one run time.
- **Daylight saving time.** The window follows real time. On the spring day the missing hour is no time at all: a
  window edge in it is the jump (02:30 becomes 03:00). On the autumn day the repeated hour has one price, so it is
  planned as one hour, but a run in it can last two real hours; a window edge in the repeated hour means its first
  pass, and once a window has ended the plan never goes back to it in the second pass. `window_start`, `window_end`,
  `next_start` and `next_change` show the real UTC offset, and for the repeated hour the pass that is still to come.
  Each edge in `runs` has the offset of the pass it lies in. To control something, use the state of the binary
  sensor, not your own reading of `runs`. A run that crosses the autumn change (the wall clock going back) can show its
  `runs` and `next_change` one hour off until the plan is made again at that change (at the latest at the change itself);
  the state is right all the time. When the UTC offset changes, the plan is made again, and the old plan is not followed
  until the new one is ready.
- **Known limits at the autumn change.** These are not fixed. The plan is made again at the change, and the status and
  reason are right after that:
  - Unpriced, the repeated hour counts as two real hours of waiting, priced as one. For a window that contains both passes
    of a priced repeated hour, this can show `insufficient_window` (`window_too_short`) until the plan is made at the change,
    although the real time is there.
  - A lock that started before the change is held by the plan to 03:00 (the end of the first pass), and the second pass is
    not counted when the window ends at 03:00 or a priced slot follows. Example: window 00:00 to 03:00, now 00:20 UTC
    (02:20 CEST), running since 00:00 UTC, minimum run 90 minutes (real end 01:30 UTC, 02:30 CET), a priced 02:20 to 02:30
    and 0.9 h needed: 2400 s are planned against 6000 real seconds, so the status is `insufficient_window` until the plan
    is made at the change.
  - A priced 02:00 to 02:30 with 02:30 to 03:00 missing: the unpriced hole counts 5400 s, against 3600 real seconds,
    because the second pass of the priced half hour is counted as unpriced.
  - A priced repeated hour is one price for two real hours, but the planner counts it as one hour when it chooses runs (known
    limitation, not fixed: the planner and the coordinator are unchanged). So a run through a cheap repeated hour can look
    cheaper than it is, and in rare cases the plan takes it over a really cheaper alternative. Example: 00:00 to 04:00 on
    the autumn day, 02:00 at 0.1 and the other hours at 0.5: the plan takes 02:00 once and one 0.5 hour (cost 0.6), where
    both passes of 02:00 (cost 0.2) would be the cheapest. Only the one day a year is affected, and only when the repeated
    hour is priced. The planner's own figures (`cost_index`, `planned_hours`, the choice of runs) show this; the sensors
    `planned_cost` and `planned_energy` do not, because they count both passes in real time (see
    [Cost and energy](#cost-and-energy)).
- **When it is planned again:** after every calculation of the home battery, when the battery entry is reloaded,
  when a run starts or stops, at the end of the window, when the running sensor changes, when the UTC offset changes
  (daylight saving), and at least every 5 minutes.

## The entities

The entity ids start with the load's own prefix, here `pool_pump`.

| Entity | Content |
|---|---|
| `binary_sensor.pool_pump_run_now` | **on** while the load should run. Off outside the planned runs, after the window, while there is no plan and while the planning switch is off. The one exception is a run that has already started and not yet reached its minimum run time: it stays on until then, also without a plan (see [Run time and restarts](#run-time-and-restarts)) |
| `sensor.pool_pump_next_start` | when the next planned run starts (a time); unknown when no further run is planned. While a run goes on, it is the start of the run after it. Its attribute `next_end` is the end of that same run (a time with its real offset, `None` without a run). With a power and known prices, its attributes `next_cost` and `next_cost_unit` are the planned cost of that same run and its unit (see [Cost and energy](#cost-and-energy)); without them the attributes are missing |
| `sensor.pool_pump_remaining` | the run time still needed in this window (hours): the run time less what the load has run so far |
| `sensor.pool_pump_planned_cost` | only with a power: the cost of the remaining planned runs, in the currency of the battery's prices (Home Assistant's currency when no unit tells it). Unknown in the cases listed under [Cost and energy](#cost-and-energy) |
| `sensor.pool_pump_planned_energy` | only with a power: the energy of the remaining planned runs (kWh). Unknown in the same cases as the cost |
| `switch.pool_pump_planning` | the planning switch, **on** by default. Off pauses the load: nothing is planned or run and `status` is `paused` (see [Pause the planning](#pause-the-planning)). It keeps its state across a restart and a reload |

The binary sensor has these attributes:

| Attribute | Content |
|---|---|
| `status`, `reason` | the state of the plan and why (see [Troubleshooting](#troubleshooting)) |
| `window_start`, `window_end` | the window planned: the one going on, or the next one when the time is outside the window, with the real UTC offset |
| `runs` | the planned runs, start and end, each with the offset of the pass it lies in (not stored in the recorder). To control something, use the state, `next_change` and `next_start` instead of reading this list |
| `need_hours` | the run time still needed |
| `planned_hours` | the run time planned from now on |
| `remaining_hours` | what is still needed and not planned yet (e.g. while the prices are pending) |
| `done_hours`, `starts_used` | the run time and the number of runs used in this window |
| `cost_index` | the sum of price × hours of the planned runs: what the plan costs for a load of 1 kW (empty when nothing is planned or part of it has no price) |
| `mandatory_only` | true while only the part that has to lie in the known prices is planned |
| `known_until` | the end of the last known price in the window |
| `resolution_minutes` | empty normally. A number when the plan was made on groups of neighbouring price periods of that many minutes instead of each period on its own (see [How the plan is made](#how-the-plan-is-made)) |
| `next_change` | when the binary sensor changes next (empty while the main fuse keeps the load off) |

Only with *Wait for room under the main fuse* on, it also has these (see [Under the main fuse](#under-the-main-fuse)):

| Attribute | Content |
|---|---|
| `fuse_status`, `fuse_reason` | what the main fuse does with the load now, and why |
| `fuse_since` | since when |
| `fuse_retry_at` | the end of the shortest pause of a paused load |
| `fuse_needed` | the free current a start needs on each of its phases (A) |
| `fuse_held_hours` | how long the load was due and kept off in this window |
| `fuse_late` | true when it can therefore not finish before the window ends |
| `fuse_missed_hours` | the run time the last window lacked because of the main fuse (empty when it lacked none) |

## Cost and energy

Set **Power (kW)** on the page to get two more sensors: `sensor.<prefix>_planned_cost` (the cost of the remaining
planned runs, in the currency of the battery's prices, read from the unit of its price sensors; Home Assistant's currency is
used only when no unit tells it) and `sensor.<prefix>_planned_energy` (the energy of the same
runs, in kWh). Without a power they do not exist, and clearing the field removes them again.

- **How they are counted.** BattMind counts them from the planned runs, not inside the planner. Energy is the power
  times the real hours of the remaining runs. Cost is the power times the sum of price × real hours for each price
  period a run covers. The prices are the plan's own prices, with the refund taken off. Only runs still to come count,
  and a run in progress counts from now.
- **Unknown, not zero.** Both sensors are unknown while a price is missing or pending for a remaining run; when the time is
  outside the window and the window has no price yet (`waiting`); when there is no plan; when the window still holds unpriced
  real time (`insufficient_window`: a missing hour counts too); and while a planned run is cut by an autumn change (below). A
  gap is never filled with 0. With prices known and nothing left to run, the figures are 0. Between an autumn change and the
  plan made after it, the figures are unknown too: the UTC offset differs from the one the plan was made with.
- **A run cut by an autumn change.** Its figures are unknown until a plan without such a run is made (see [Known limits at the
  autumn change](#how-the-plan-is-made)). The plan is made again at the change at the latest. A plan made earlier can already be
  one without it, since the plan is made again at least every 5 minutes; then the figures show at once.
- **The cost of the next run.** The next-start sensor's attribute `next_cost` is the planned cost of that one next run, with the same
  rules as above, rounded to 2 decimals; `next_cost_unit` is its unit. It is not part of `planned_cost` and it is absent when its cost is
  unknown. It is a calculation from the prices, not a measurement. The dashboard and the overview show it next to the next run.
- **Updated** at least every minute, and again when the plan is made.
- **Negative prices** give a negative cost, as the price itself does.
- **Compared with `cost_index`.** The `cost_index` attribute on the binary sensor (per 1 kW) and `planned_hours` are the planner's
  own figures. On the autumn day, with a priced repeated hour, they count that hour once, while a run through it lasts two real
  hours. So the sensors can differ from them: the sensors count both passes in real time (price × real hours). Compared with
  `cost_index` × power, a positive price makes the sensor's cost larger (the repeated hour counts twice) and a negative price
  makes it more negative. This is a known limit of the planner (see [Known limits at the autumn change](#how-the-plan-is-made)),
  not an error; the sensors are the figures to use for cost.
- **Not for the Energy dashboard.** The sensors have no state class, so no long-term statistics are kept for them. They
  show what the remaining plan will cost and use, not what has been used.

## On the dashboard

The home battery whose prices a load uses shows its flexible loads in the **Settings** view, in the group *Flexible loads*.
All enabled loads of the battery share one section, *Runs and planned cost*. Each load has two cards in it, its entity rows (a card titled with the load's name) and then its Markdown:

- **Entity rows**: *Planning* (the switch), *Run now*, *Next start*, *Run time left* and, only when the load has a power, the planned cost and energy
  of the remaining runs. A row is tapped to open its entity (more-info). A row whose entity is missing or disabled is left out.
- **Markdown** under the rows, for what the rows do not show: *Next start* as the next run's start and end (for example
  `2026-12-20 01:00–04:00`; the end shows its date only when it is another day), the status and reason, the planned window
  and the hours done and planned. The next run's end is the `next_end` attribute of the next-start sensor, from the same run. With a
  power and known prices, the cost of that same run follows the start and end, for example `2026-12-20 01:00–04:00 · 1.20 DKK` (the
  unit of the prices, two decimals). It is left out when the cost is unknown, never shown as 0. A load that waits for room under
  the main fuse also has the row *Main fuse*: whether it runs, waits or is paused, why, how long it was kept off, when a paused
  load can start again, and whether it can't finish in time.

Unknown or unavailable values show –. The Read more of the section explains each row and what the Markdown shows. The
section is only there while an enabled flexible load uses that battery; with none, the group does not show. A load that is
renamed, disabled, set up, changed or removed is followed when the dashboard is made again (the battery's dashboard is not
reloaded). A dashboard you have edited in the UI keeps your copy until you reset it.

## In the battery's overview

The overview of the home battery (the `overview` attribute of its overview sensor) has a short **Flexible loads** section after
the plan, written like the other overview sections: a centred block with the heading `## 🔌 Flexible loads ##` and a rule after it.
It has one line per enabled load of that battery. While the load runs it says until when (`running now until 16:00`); the
next run is written as start and end, as on the dashboard, with its cost when it is known (`· 1.20 DKK`); `none planned` means a plan without a run; a load that waits, or
has no prices yet, shows its status in short (a paused load shows `paused`); `unknown` means its plan is not known (for example no prices or no battery).
A load that the main fuse keeps off says `Waits for room under the main fuse` or `Paused by the main fuse`, and one that therefore
can't finish before its window ends says so at the end of its line.
Without a flexible load the overview has no such section.

The section is written from the entities of the loads on the event loop whenever a load changes, so it does not wait for the
next plan of the battery. It is not part of the plan history that the overview keeps.

## Use it in an automation

BattMind does not switch anything. Make an automation that follows `binary_sensor.<prefix>_run_now`. For a pool pump
or a water heater on a switch:

```yaml
alias: Pool pump follows BattMind
triggers:
  - trigger: state
    entity_id: binary_sensor.pool_pump_run_now
    to:
      - "on"
      - "off"
  - trigger: homeassistant
    event: start
actions:
  - if:
      - condition: state
        entity_id: binary_sensor.pool_pump_run_now
        state: "on"
    then:
      - action: switch.turn_on
        target:
          entity_id: switch.pool_pump
    else:
      - action: switch.turn_off
        target:
          entity_id: switch.pool_pump
mode: restart
```

- **What a restart or a reload does to the sensor.** The binary sensor is never restored from its old state. After a
  Home Assistant restart, or a reload of the entry (e.g. after saving *Configure*), it is **off** until the home battery
  has made its first calculation (usually within a few minutes), except while a restored run is still inside its minimum
  run time: then it is **on** for the rest of that time (see [Run time and restarts](#run-time-and-restarts)). It is
  never on by a guess. When the plan is made, the sensor follows it: on if the time now lies in a planned run, else off.
- The example above is still the recommended pattern for a device that can be stopped for a few minutes. A state
  trigger without `from` also fires when the entity is added, so after a restart or a reload the device is switched
  to the sensor's first state (off, or on during a restored minimum run time) and then follows every change; the
  `homeassistant` trigger covers a start where the automation is ready after the sensor. A device that should no longer
  run is never left on. The price is that a restart can interrupt a run for the minutes until the plan is back; if
  the plan then says on, the sensor turns on and the device starts again. BattMind counts that as the same run, not a
  new start, when the plan is back within 10 minutes (see below); the minutes the device was off are not run time.
- If the device must not be interrupted by a restart, use two triggers instead, `from: "off"` `to: "on"` and
  `from: "on"` `to: "off"`, and leave out the `homeassistant` trigger. The device is then left alone over a
  restart, but one that should have stopped by then keeps running until the sensor next turns on and off again. Set a
  **Running sensor**, so BattMind sees that the device still runs.
- Choose the device's own switch, or a sensor of the device, as the **Running sensor**: the run time is then what
  the device really ran, also when you start it by hand (but not while the planning is paused, see [Pause the planning](#pause-the-planning)).
- A washing machine or a dishwasher that runs its programme by itself: start it when the sensor turns on, and don't
  switch it off when the sensor turns off. Set the run time to the programme's length and turn on *In one go*.

## Pause the planning

The switch `switch.<prefix>_planning` on the load's device turns the planning on and off. It is **on** by default, and you can use it in your own automations, e.g. to plan only when a condition holds.

- **Off** pauses the load: no run is planned and none starts. The binary sensor *Run now* is off, and a run that is going on stops at once (your automation then switches the device off, as above). `status` is `paused` and `reason` `paused`. The next start and the planned cost and energy are unknown, not zero. The run time already done in this window is kept and is not planned again.
  While paused BattMind counts no run time at all: a run by hand, or one that the running sensor shows, is not counted during the pause, because BattMind does not follow the load then. After the switch is on again a run that is going on is counted from then on when a running sensor shows it; without a running sensor only the planned runs count, so a run by hand is never counted.
- **On** plans the rest of the window at once, not at the next hour. A plan made before the pause is never used again, and a calculation that was still running while the switch changed is never shown either: it is made again.
- A run that is going on when the switch is turned off ends there. Switching on again is a new start: it counts against *Most starts per window*, and the minimum run time of the run that ended does not hold it. With *In one go*, or when it was the last allowed start, the rest of the window may not run at all.
- The diagnostics download of a flexible load shows the switch as `runtime.planning` (`true` = planning on). The battery's debug export leaves out the section of the flexible loads in its overview text (their names and run times); no other flexible-load data is added to it.
- The switch keeps its state across a Home Assistant restart and a reload of the entry. It is not in a backup: a load that is set up again after a restore starts with the switch on, and an existing load keeps its state.

An example that plans the pump only while the pool cover is open:

```yaml
alias: Pool pump planned only while the cover is open
triggers:
  - trigger: state
    entity_id: cover.pool_cover
  - trigger: homeassistant
    event: start
actions:
  - if:
      - condition: state
        entity_id: cover.pool_cover
        state: "open"
    then:
      - action: switch.turn_on
        target:
          entity_id: switch.pool_pump_planning
    else:
      - action: switch.turn_off
        target:
          entity_id: switch.pool_pump_planning
mode: restart
```

When the cover closes during a run, the switch goes off and that run ends there (your automation switches the pump off, as above). When the cover opens again the switch goes on and the rest of the window is planned as a new start: it counts against *Most starts per window*, and with *In one go* or as the last allowed start it may not run at all.

## Run time and restarts

- The run time is counted in real time, only inside the window. It starts again at 0 when a new window begins.
- It is kept in `.storage/battmind.<entry id>.flexible` (written at once when a run starts or stops and when a new
  window begins, at least once a minute while a run goes on, and when Home Assistant stops or the entry unloads).
  Deleting the entry deletes the file.
- After a restart the run time comes back only for the window that is still going on. A run that went on when Home
  Assistant stopped is only continued, with its minimum run time, when it was last written at most 10 minutes ago
  (the time Home Assistant was down included); the time it was down does not count as run time. After a longer stop the
  run counts as ended when it was last written. A restart or a reload never makes a hold longer: all the holds in a row
  last 10 minutes at the most. A restored run counts run time only from when it is seen running again (the running
  sensor on, or without one the binary sensor on). If it is not known whether the start of that run was already
  counted, it is counted again: the number of starts is never too low. The run time is restored before the entities
  are added, so the binary sensor's first state already shows a restored minimum run time (a load that waits for room under the
  main fuse needs more for that, see [No measurement, or no grid](#no-measurement-or-no-grid)).
- The state of the binary sensor itself is never restored: the plan is made again. The planning switch is kept in the same file, so it survives a restart and a reload, also while the settings are invalid (then only the switch is written, no run time). It is not in a backup: a load set up again after a restore starts with the switch on.
- **A run is held, not ended, while there is no plan.** If the home battery is missing, not loaded (also while it
  reloads), has no prices yet, or the calculation fails (`reason` on the binary sensor says which), BattMind plans without
  any price: nothing new starts, and the binary sensor is on only for the rest of the minimum run time of a run that
  is going on. That run is held: it does not count as stopped and does not use up another start, until a plan is made
  again or 10 minutes have passed since the last plan (after a restart: since it was last written). While a run is
  held, the time is not run time. Without a *Running sensor*, when the minimum run time is over and the binary sensor
  is off, the load has really stopped: if it runs again before the hold ends, it is the same run and not a new start,
  but it gets a new minimum run time from then. With a *Running sensor*, off from that sensor is a real stop, also
  during a hold: the run ends at once. Nothing is held when nothing runs.
- **A running sensor that is unknown or unavailable** (a short Wi-Fi drop, or a restart before its integration is
  loaded) keeps the state the run had: the run is held and its time is not counted. If it stays unknown for 10 minutes
  without a break, the run counts as stopped from the time the sensor was last known.
- With the example automation above, a restart or reload switches the device off (unless a restored minimum run time
  keeps the sensor on), so the run going on is interrupted there; it goes on as the same run if the plan turns the sensor
  on again within the 10 minutes. A run can only go on over a restart when the device keeps running (the automation
  with two triggers); choose a running sensor, so BattMind sees that it still runs.
- **Known limitation.** A run counts as ended when its minimum run time is over and the home battery has been without a
  plan for more than 10 minutes (or Home Assistant was down for more than 10 minutes). That start has then been used.
  With *In one go*, or when it was the last allowed start, no new run can start in the same window: `status`
  `insufficient_window` with `reason` `no_starts_left`, and the rest of the run time is not run until the next window.
  If that matters, use *Most starts per window* with a spare start instead of *In one go* where the device allows it.
- **Known asymmetry with a running sensor.** Without a *Running sensor*, a run whose minimum run time is over is held while
  the binary sensor is off and there is no plan (see above), so it can go on and is not a new start. With a *Running
  sensor* it is not held: the sensor's own state decides. On keeps the run going (and counted); off ends it at once, and
  that stop is counted. So if the device is switched off while there is no plan (the home battery is missing), *In one
  go* allows no new run when the plan comes back, and the rest of the window does not run (`no_starts_left`). The
  automation's switch-off is not swallowed by the hold. Choose the running sensor when a switched-off device must count as
  stopped; without one, a run still going when there is no plan is held for up to 10 minutes.

## Under the main fuse

Turn on **Wait for room under the main fuse** for a load, and BattMind keeps it under the [main fuse](main-fuse.md) together
with the batteries' grid charging and Cable Juice Planner's cars. It is off by default, and a load without it behaves as
described above and is not counted.

It needs the load's power, the phases it is on, and BattMind's **Main fuse** entry with *Protect the main fuse* on. Without a
protected main fuse the load follows its plan alone, and `fuse_status` is `inactive` with the reason.

**Only *Run now* is held back.** The prices are the same, and the plan is made as before. While a load is due but kept off, the
plan is made again as usual, so the run time that is lost is planned later in the window when it still fits, maybe at a higher
price.

**The pause protects nothing unless your automation also turns the device off when *Run now* goes off.** BattMind only turns the
binary sensor off. An automation that only turns the device on (as recommended for a washing machine) makes the load wait for
room, but nothing stops it afterwards: turn *May be paused* off for it, so that BattMind does not count on it.

### When a load may start

- **Room on every phase it is on:** the fuse less the margin, less what the phase sensor shows, less what a battery, a car or
  another load was just given and does not draw yet, and less what a battery began to take from the grid, or stopped discharging,
  by its own sensor until a phase reading taken 20 seconds later (not what it takes from the sun). The room must cover the load's current and a fifth more (at least 1 A, at
  most 3 A) for its start. Example: 2.3 kW on one phase at 230 V is 10 A and needs 12 A. A motor's short start surge is
  much higher; it lasts less than a second, and is not measured.
- **At once** when there is room as it becomes due. A load that had to wait, or was paused, starts when the room has lasted for a
  minute, so it does not follow every kettle. With Cable Juice Planner's grid connection there, every start waits that minute: the
  cars ask for their current a moment after the same cheap hour begins.
- **On a reading of the last minute.** An older one starts nothing (`no_measurement`), also while a running load still goes on with
  it. A sensor that reports every two minutes works, but a start then waits for its next report. Some integrations write a value
  only when it changes, so a phase that stands still looks old: it counts as measured while another of the three phase sensors of
  the same device reports a number (one that goes unavailable is no sign of life). Phase sensors without a device in Home Assistant (e.g. from YAML templates) each need a report of
  their own; a load then waits until the phase moves.
- **One at a time:** at least 20 seconds between two starts. The load with the least time to spare in its window goes first; a
  smaller one may pass one that does not fit.
- **The same room is not given twice.** Until the meter shows a load that was started, its current is kept free (for at most
  15 minutes; for a load that may not be paused as long as it runs, since nothing would stop it when it draws at last), also from
  the batteries' starts and raises. When the meter shows it, it is not counted again. A battery's or a car's
  own sensor and the meter seldom change in the same moment, so a load only counts as shown while they stand still and agree. With
  a battery that follows the house all the time, or whose sensor reports less than every 20 seconds or so, that can take the whole
  15 minutes (or the whole run of a load that may not be paused): another load may then wait although there is room. A battery
  that was told to charge from the grid and still discharges can't be told from the load either, for the first two minutes (its
  standby use of less than 0.5 A does not count). A load that may not be paused and starts in those two minutes can therefore
  keep its room for its whole run, although the meter shows it. A battery whose discharge goes up and down with the house keeps the largest fall
  of the last 20 seconds or so free in the same way.
- **A load that takes its power late**, e.g. a heat pump that takes all of its current only 20 minutes after its start, is not
  mistaken for a load that was started after it. What the meter has not shown of the first load yet may be what it shows next, so
  the later load's room is kept until the meter shows enough for both. That has a limit: a later load that may be paused keeps its
  room until 15 minutes after its own start, as always. One that may not be paused keeps it for 15 minutes more after the meter showed
  enough for that load alone. If the meter never shows enough for it (it draws less than 80 % of the power you entered), the first load
  adds to its room for 15 minutes in all; the 15 minutes begin again when another load starts on the phase, or when one of the loads
  just started becomes late itself. The same goes for several loads that were just started: a large one on the meter does not
  stand for a small one as well. After a restart of Home Assistant, or when the option is turned off and on, a load that may be paused
  and has run for more than 15 minutes counts as one that may take its power late. The price: beside a load that runs and takes nothing
  (a warm water heater), a later one can keep its room for those 15 minutes more. Of a load that draws steadily below the power you entered,
  only the part it never takes is asked for: beside a heat pump of 7 A that draws 5 A, a later load of 5 A or more does not wait longer.

### When a load is paused

When a phase is above the fuse less the margin:

1. the batteries' charging from the grid gives way first, as it does without the loads,
2. then Cable Juice Planner's cars,
3. the flexible loads last: one that has just started, then the smallest one that is enough.

A load is paused at once for the part that the batteries and the cars can't cover, and for all that is left after 20 seconds
(batteries) and 40 seconds (cars). BattMind does not know what a load takes just then (a warm water heater takes nothing), so when
the phase is still over 20 seconds after a pause, **every load on it that may be paused is paused**; so they are **at once when a
phase is above 1.25 times the fuse**. BattMind looks at every report of a phase sensor and every 10 seconds, so with sensors that
report, all of them are off after **at most 80 seconds**, at no more than 1.25 times the fuse. An overload is only over when the
phase has been within its limit for **45 seconds without a break**. One that flickers is one overload: all the time it is over counts
together, and it is over for at most 80 seconds in all before the loads are off. So beside a battery that charges up to the limit, a
house that goes up and down much and often can pause a load although the battery gives way every time. If that happens often, choose a lower max
charging power. To this comes the time your automation and the device take. How long this is safe depends on the fuse: a gG fuse of 16 to 63 A carries 1.25 times its current for at least an hour, a circuit breaker is only sure to carry 1.13
times for that long, and trips earlier the more it is over.

- **A pause lasts at least 10 minutes**, also over a restart. That goes for a phase sensor that drops out for a moment too: one
  missing reading is a pause of 10 minutes. For 15 minutes from its start, the load's room is kept from the batteries' starts and
  raises, so the two do not take turns.
- **A pause is not a stop:** its time does not count as run time, and going on is not a new start. It does break *In one go* and
  the minimum run time: the fuse comes first.
- **A load that may not be paused** goes on whatever the phase carries, and `fuse_reason` says `overload`. Its start still waits
  for room.

### No measurement, or no grid

A phase sensor on the load's phases without a number, in a unit that is no current or power, or without a report for 5
minutes: nothing starts, and a load that may be paused is paused at once, as the batteries' grid charging stops then. The same
holds while the *Grid available* sensor of the main fuse says off. A load that may not be paused goes on, with the reason
shown.

The same goes for the cars: while Cable Juice Planner can't tell what they draw and want (it needs all three phase sensors), nothing
starts (`no_measurement`), also a load on another phase. What runs is on the meter and goes on, but in an overload the cars are
not waited for. An older Cable Juice Planner that never tells it is left out, as before.

**Only a *Running sensor* that says on lets a load go on without room.** That goes for every load: after a restart of Home
Assistant or a reload, when the home battery had no plan for a while, and when *Protect the main fuse* is turned on during a
run. Without a running sensor, or while it is unknown, nobody can tell whether the load is on (after a power cut its plug may be
off), so it starts like any other: *Run now* goes off until there is room. If your automation turns the device off with *Run now*,
**the run is then interrupted, also for a load that may not be paused.** Choose a running sensor for a washing machine to avoid
it. When the sensor says off later, the run is over, as without the main fuse, and another one starts like any other.

*On* must also be from after *Run now* last went off: the sensor has to report it at least 20 seconds later, since one that is asked
once a minute still says on for a while after your automation turned the device off. After a restart of Home Assistant with *Run now*
off, the first state does not count (it may be a restored one), only the next report. A run that was on when Home Assistant stopped,
and is still inside its minimum run time, goes on when the sensor says on. A sensor that only reports changes gives no such report:
the load then waits for room.

**After a restart of Home Assistant** a load that may be paused is on again at once, for the rest of its minimum run time, only when
its *Running sensor* says it is on and its phases have fresh readings within the limit; for one that may not be paused the sensor is
enough. Otherwise (no running sensor, or the phase
sensors are not there yet, as they often are not so early) *Run now* goes off and the load starts again when there is room: nobody
can tell whether its current is already in the reading.

No load starts while its phase sensors are gone, however long that is: `fuse_status` says `waiting` or `paused` with
`no_measurement`, `fuse_held_hours` grows, and `fuse_late` tells when it can't finish in time.

### What it says

| `fuse_status` | Meaning |
|---|---|
| `inactive` | the main fuse does not count for this load: `no_main_fuse`, `protection_off`, or `not_set_up` (its power or phases are missing) |
| `ready` | the load is not due now |
| `waiting` | due, but kept off |
| `running` | due and on. A reason here is a warning for a load that may not be paused |
| `paused` | it ran and is kept off for at least 10 minutes |

| `fuse_reason` | Meaning |
|---|---|
| `no_room` | too little room on one of its phases, or the room has not lasted for a minute yet |
| `kept_for_car` | there would be room, but it is kept for a car of Cable Juice Planner that asks for current and does not draw it yet |
| `one_at_a_time` | another load has just started |
| `too_big` | the load needs more than the fuse less the margin: check the power, the phases and the fuse |
| `no_measurement` | a phase sensor gives no fresh reading, for a start none of the last minute, or Cable Juice Planner can't tell what its cars draw |
| `islanded` | the grid is gone |
| `overload` | the phase was above the fuse less the margin |
| `error` | the check failed: see the log. Nothing starts, and what may be paused is paused |

### Limits

- It is reactive: a load that comes on by itself is over the fuse until the next reading. Keep a margin, and use phase sensors
  that report every few seconds. A sensor that goes silent keeps its last value for up to 5 minutes.
- A waiting load does not take room from a battery that charges or from a car: it can wait for hours while they use it.
  Then `fuse_late` says that it won't finish in time. Give the load a longer window, or choose a lower max charging power.
- Room is also kept for a car that asks for current and is stopped, e.g. because there was no room for it: Cable Juice Planner
  still wants to start it (`kept_for_car`). A car whose power sensor has no fresh number counts twice, with what the meter shows and
  with all it asks for: give its charger a power sensor that reports.
- Cable Juice Planner does not know what a load was just given. When a car takes the same room, the car is lowered when the
  meter shows it. With an older Cable Juice Planner, or without one, only what the meter shows counts. A car that is not behind
  the phase sensors gets its room kept only as far as Cable Juice Planner tells it.
- Use the highest power the load takes. A load that may be paused and takes its power late (more than 15 minutes after its start),
  and any load that takes it in turns (a thermostat), is only counted while the meter shows it: when it draws, the phase can be
  overloaded until the batteries, the cars or the loads that may be paused have given way.
- The room of a load that may not be paused can be kept twice for its whole run, with what the meter shows and as kept free: when it
  was taken over from its *Running sensor*, when something else in the house went off just as it started, or when it started less
  than 15 minutes after a load that runs and does not take its power. Other loads and the batteries then get less.
- A load that takes its power late can still be taken for a later one: when it draws after the times above are over, or when
  something else in the house was taken for it, e.g. an oven of 8 A that was on for 30 seconds while no other load was waited for.
  And of several loads that were just started, about half of the smallest one's current can be missing and they still count as shown: a load
  that draws a little more than half of its power, and the rest later, gets no room for the rest. In both cases the phase can be
  overloaded until the batteries, the cars or the loads that may be paused have given way.
- Another device in the house can be taken for the load: while BattMind waits for the meter to show a load that was started (up to 15
  minutes, for one that may not be paused as long as it runs), a device that takes about as much for more than 30 seconds, e.g. an oven,
  looks like it. The load's room is then no longer kept, and a second load can take it when the device goes off. When the first load
  draws at last, the phase is overloaded until the loads that may be paused are off; two that may not be paused are not stopped.
- Charging from the grid that BattMind did not ask for (your own automation, or the battery's app) counts as charging from the sun,
  which the meter does not show. When it rises while a load has just started, the rise can be taken for that load: up to the
  load's current too much is then given away, until the next reading shows the overload.
- A load on two phases can't be chosen: use three phases with a power that gives the right current on the busiest one
  (power = current × voltage × 3).
- A phase sensor without a sign reads an export as an import, so with much solar power a load can wait although there is room.

## Several loads

Add one entry per load, each with its own prefix. Each load is planned on its own: two loads can choose the same
cheap periods. BattMind only checks that they fit under the main fuse together for the loads with
[Wait for room under the main fuse](#under-the-main-fuse) on; the others are not counted beyond what the phase sensors
show. The home battery's plan does not know about the loads beyond the house consumption it measures.

## Flexible load or cheap hours?

The home battery also publishes `binary_sensor.<prefix>_cheap_now` and `binary_sensor.<prefix>_expensive_now`
([Values for other consumers](actions.md#values-for-other-consumers)): the same cheapest and most expensive whole
hours of each day for every consumer. Use them for a simple rule such as a heat pump's SG Ready input. Use a flexible
load when a device has to run a number of hours within its own window: it counts the time the device has run, keeps a
minimum run time and the number of starts, and uses the price interval of your prices.

## Troubleshooting

**The plan says run, but the binary sensor is off.** With *Wait for room under the main fuse* on, look at `fuse_status` and
`fuse_reason` (see [What it says](#what-it-says)).

`status` on the binary sensor:

| `status` | Meaning |
|---|---|
| `planned` | the run time is planned in the cheapest known periods |
| `done` | the run time of this window is covered (`reason` `need_covered`; `min_run_lock` while a started run finishes its minimum run time) |
| `prices_pending` | part of the window has no price yet: only what has to lie in the known prices is planned. `reason` `waiting_for_prices`, `waiting_for_prices_constraints` (with *In one go*, the most starts or the minimum run time nothing can be planned safely yet) or `continue_running_block` (the run going on is the last start and carries the rest) |
| `no_prices` | there is no known price in the rest of the window (`no_real_prices`) |
| `waiting` | the time is outside the window and the next window has no price yet (`window_not_priced`), or not enough of it to plan anything (`waiting_for_prices`) |
| `insufficient_window` | the run time still needed no longer fits in what is left of the window, with the minimum run time and the most starts. Everything that still fits is planned. `reason` `window_too_short` or `no_starts_left` (all starts used, e.g. after a run ended by a long outage: see [Run time and restarts](#run-time-and-restarts)) |
| `paused` | the planning switch is off (`reason` `paused`): nothing is planned or run, and the run time already done in this window is kept. Switch planning on to plan the rest of the window at once |

`reason` `work_budget` comes with `prices_pending`, `no_prices` or `waiting`. The prices have so many gaps that the
calculation was kept small by planning time without a price together with priced time, so the plan waits instead of
planning part of the window (`resolution_minutes` shows the group length). It goes away when the missing prices are
published. A lower *Most starts per window*, *In one go* or a shorter *Minimum run time* also makes the calculation
smaller.

When no plan can be made from the home battery's prices, `reason` says why first (below). `status` is then that of a plan
without any price: typically `no_prices` (`waiting` outside the window, `done` when the run time is covered or a minimum
run time still runs), and `runs` holds at most the rest of a started run's minimum run time. `status` is empty only right
after the start, before the first calculation, and with invalid settings.

| `reason` | Meaning |
|---|---|
| `starting` | the entry has just started |
| `no_battery` | the home battery chosen under *Prices from* no longer exists: choose another under *Configure* |
| `battery_not_loaded` | the home battery is not loaded (yet), e.g. right after a restart or while it is disabled |
| `no_price_provider` | the home battery's prices are not ready yet |
| `invalid_settings` | the stored settings cannot be planned: open *Configure* and save them again |
| `error` | the calculation failed: see the log |
| `paused` | the planning switch is off (see [Pause the planning](#pause-the-planning)) |

**The binary sensor is off right after a restart.** It comes on again when the plan has been made and says the load
should run now, which needs the home battery to be loaded and to have made its first calculation (usually within a few
minutes). Only a restored run that is still inside its minimum run time keeps it on in between (under the main fuse with conditions of
its own, see [No measurement, or no grid](#no-measurement-or-no-grid)).

**A battery action gives "is not a BattMind config entry".** The actions of the home battery, e.g.
`battmind.enforce_planning`, work on home batteries only. A flexible load (like the main fuse) is not one: with its
entry as `config_entry_id` they give this error, and without a `config_entry_id` they skip it. `battmind.import_data`
gives the same error for a flexible load. An id that is no BattMind entry at all, or a home battery that is not
loaded, answers "BattMind config entry ... is not loaded".

**Nothing is planned for tonight.** Look at `status`: with `prices_pending` or `waiting` the prices of the rest of
the window are not published yet. The plan is made as soon as they are.
