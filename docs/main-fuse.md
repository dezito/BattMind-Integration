# Main fuse

<!-- {% raw %} -->

When the battery charges from the grid at full power, the house and an electric car can push a phase above
the main fuse. There are two ways to prevent that: a fixed charge power that leaves room for the rest, or
BattMind's live limit, which follows the phases at the main meter.

BattMind never changes the plan because of the fuse. It plans the kWh as before, and only the power that
*Charge from grid* uses is limited. A battery that charges more slowly may get fewer kWh in a cheap hour.

## Without phase sensors: a fixed charge power

Choose the power in *Charge from grid* from the fuse, not from the battery:

> power = (main fuse − 1 A margin − the house's usual peak on a phase) × 230 V × the phases the battery charges on

Example: a 25 A main fuse, a house that rarely uses more than 10 A on a phase, a three-phase inverter:
(25 − 1 − 10) × 230 × 3 = 9660 W, so use at most 9600 W. With a car that charges at the same time, take its
current off as well, or give the car priority with Cable Juice Planner's
[load balancing](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/docs/load-balancing.md).

If the inverter has its own limit for the grid (on Victron the *AC input current limit*, see
[Victron](inverters/victron-gx.md#before-you-start)), set it to the fuse as well: it works even when Home Assistant
does not.

## With phase sensors: the live limit

With a current or power sensor per phase at the main meter (a HAN/P1 reader, a Shelly EM3 …), BattMind
calculates, every 10 seconds and whenever a phase sensor changes, how much power the battery may take from the
grid now. The sensor **Grid charge limit** (`sensor.battmind_grid_charge_limit`) shows it, and the blueprint charges
with it.

### Setup

The main fuse is an entry of its own, shared by every BattMind battery (and by Cable Juice Planner's cars):
*Settings → Devices & services → Add integration → BattMind → Main fuse*. It is added once; change it later under its
own *Configure*. When Cable Juice Planner has a shared grid connection, the page is filled in with its fuse, margin,
voltage, phase sensors and island fields.

| Field | Meaning |
|---|---|
| Protect the main fuse | turns the limit on. Off: every battery's sensor shows its max charging power, and nothing is limited |
| Main fuse L1/L2/L3 | the main fuse per phase (A) |
| Margin | current kept free below the fuse on every phase (default 1 A) |
| Phase voltage | converts between current and power (default 230 V) |
| Phase sensor L1/L2/L3 | current (A, mA), power (W, kW) or apparent power (VA, kVA, mVA) per phase at the main meter. All three are needed while the main fuse is protected; an energy (Wh, kWh), a reactive power (var, kvar) or any other unit is no reading |
| Home battery priority | whether the batteries or Cable Juice Planner's cars get the current first, see [below](#together-with-cable-juice-planner) |
| Grid available (island operation) (optional) | a binary sensor that is on while the grid is there and off when it is gone. Used by Cable Juice Planner and shown on the main fuse's own sensors: BattMind itself changes nothing |
| Island limit | the most current per phase (A) Cable Juice Planner's cars may draw while the grid is gone: what the inverter's backup output can give, less what the house itself needs. 0 = none (default). While the sensor above is off, the cars may draw at most this when it is lower than the main fuse; only an explicit off counts, unavailable and unknown change nothing. See [island operation](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/docs/load-balancing.md#island-operation) |

Each battery has a page of its own, in its first setup and under *Settings → Devices & services → BattMind → (the
battery) → Configure → Main fuse*:

| Field | Meaning |
|---|---|
| The battery charges on | three phases (the same current on each), or the one phase a single-phase inverter is on |
| Least charging power | below this the limit is 0 (default 500 W): many inverters can't charge with very little power |

Then choose the sensor in the [blueprint](actions.md#the-blueprint) under **Grid charge limit (main fuse)**, and use
`{{ grid_charge_power }}` as the power in *Charge from grid* (see [per inverter](#per-inverter) below).

### The main fuse's own sensors

The main fuse has a device of its own (**BattMind – main fuse**) with sensors that show what the phase sensors and the
batteries do. They only show: nothing here changes a limit. They work without any battery, and with *Protect the main fuse* off
(the status then says so). Cable Juice Planner's grid connection has a similar set (`sensor.cjp_site_…`, see its
[sensors](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/docs/load-balancing.md#sensors)): the same keys for
what is left, the grid current, the house current, the status, the island sensor, the load, the count and the power; its *Allocated*
is what its cars are given (BattMind's is what the batteries may take), its statuses differ a little (BattMind has *Protection off*,
Cable Juice Planner has no such status), and each shows the other's power too.

| Entity | Content |
|---|---|
| `sensor.battmind_site_available_l1` … `l3` | the current left on each phase (A): the main fuse minus the margin minus what the phase sensor shows, never below 0 |
| `sensor.battmind_site_grid_l1` … `l3` | the current the phase sensor shows (A, without its sign: an export counts like an import). It is everything behind the main meter: the house, the cars and the batteries together (Cable Juice Planner's *Grid current* is the same, its *House current* is without its cars) |
| `sensor.battmind_site_status` | **Protecting the fuse** (`active`), **Protection off** (`off`), **No phase sensors** (`no_sensors`), **No measurement** (`no_measurement`: a chosen phase sensor is missing, silent for 5 minutes or in a unit that is no current, power or apparent power), **Over the fuse** (`overloaded`: a phase shows more than its main fuse) or **Island operation** (`islanded`, see below). The fuse, the margin, the switch and the island limit as attributes |
| `sensor.battmind_site_house_l1` … `l3` | the house's own current per phase (A): what Cable Juice Planner's site says the meter shows without its cars, less what the batteries take (their power sensor over the phases they are on; a battery that discharges hides that much of the house from the meter). **Unavailable** without Cable Juice Planner's site, with a battery whose power sensor has no fresh number, or without a fresh phase reading: never a guess. Not below 0. **Net of solar**: the meter shows the house, the cars and the batteries less what the solar produces, so with solar on the value is the house less the solar, and it is only right while every phase imports (a phase sensor has no sign here: an export reads like an import, so with export or a battery that discharges into the grid the value is too high) |
| `sensor.battmind_site_load` | how much of the main fuse the busiest phase uses (%), above 100 when it is over |
| `sensor.battmind_site_members` | how many batteries are behind the main fuse; each one's prefix, limit, reason and whether it charges from the grid as attributes |
| `sensor.battmind_site_allocated` | what the batteries that charge from the grid may take together now (W): the sum of their *Grid charge limit* (the same `batteries` attribute). Unavailable while one of them has no limit yet |
| `sensor.battmind_site_cars_allocated` | what Cable Juice Planner's cars are given together now (W), from its site. Unavailable without Cable Juice Planner's site |
| `binary_sensor.battmind_site_islanded` | on while the grid is gone and an island limit is set: the *Grid available* sensor says **off** (explicitly: unknown and unavailable change nothing, the last explicit state stays) and the *Island limit* is above 0, while *Protect the main fuse* is on. Off otherwise. The island limit and whether it is below a fuse as attributes |

A value that needs a phase sensor with no fresh number is **unavailable**, never 0 and never the whole fuse, so an automation
that uses it can't mistake a lost meter for free room. The load is unavailable until every chosen phase is measured: the busiest
phase can't be told before. A phase without a sensor chosen has no numbers.

While the grid is gone and an island limit is set, the status says **Island operation** and the phase sensors are not read (they are on
the grid side and show nothing of what the house and the cars draw from the backup): the grid, left, house and load values are
unavailable. It is only shown: BattMind itself does nothing because of it, the limit for the cars is Cable Juice Planner's.
A reload of the main fuse starts from *not islanded* until the sensor says *off* again. With *Protect the main fuse* off, Cable Juice
Planner uses its own phase sensors and island fields, so its numbers can then differ from these.

### How the limit is calculated

- **Room per phase:** the fuse minus the margin minus what the phase sensor shows. The phase with the least room
  decides, so a three-phase battery gets three times that.
- **Never above** the battery's max charging power from the BattMind setup, and the power is rounded down to 10 W.
- **Lower at once:** when a phase goes above the fuse minus the margin, the limit goes down by the excess right away.
  A cut that the meter does not show yet (within 20 seconds, until the battery's power shows it) is not counted twice.
  The limit reacts to what the meter shows: a load that comes on is over the fuse until the next reading.
- **Higher slowly:** at most 2 A per phase, once a minute, on a phase reading taken at least 20 seconds after the last
  change (phase sensors that report less than every 40 seconds or so make it slower), and only while the battery really
  charges with at least 90 % of the limit. A battery that charges with less (full, warm, held back by the inverter) does not make the limit
  climb without end.
- **Below the least charging power** the limit is 0. While BattMind's action is *Charge from grid*, it starts again
  only a minute after the last change, so the battery does not start and stop every few seconds.
- **The start** of grid charging (and the start again after such a pause) takes the free room at once, but of the
  current Cable Juice Planner's cars hand over at most 2 A per phase: the rest comes with the raises. When the free room
  plus 2 A is below the least charging power, the battery waits until the house or the cars leave room.
- **No measurement, no grid charging:** a phase sensor of the battery's phases without a number, in an energy unit or
  another unit that is no current, power or apparent power (a reactive power in var alone tells nothing about the
  current), or without a report in the last 5 minutes makes the limit 0. So does an error in the calculation (reason
  `error`). Missing data never gives more power. Cable Juice Planner reads such other units as amps; with its phase
  sensors BattMind still treats them as no reading, so the battery then doesn't charge from the grid while the cars do.
- **Apparent power** (VA, kVA) is divided by the phase voltage: that is the phase's current, also with a power factor
  below 1. A power in W divided by the voltage is lower than the current then: with a power factor of 0.8, 20 A shows as
  16 A, more than a 1 A margin covers. Use a current or apparent power sensor when the meter has one, or a larger margin.
- **Outside grid charging** the sensor shows what would be free now. A rise of less than 200 W is not written (nothing
  follows it then), a fall always is. A discharging battery hides part of the house's consumption from the meter, so its
  discharge is subtracted (the max discharge power while the battery's power sensor has no reading). This needs the
  battery power's sign to be right (*Invert power flow* in the setup): a wrong sign makes the first limit too high by the
  discharge, until the first cut. A discharge that just ended (or fell) by the battery's power sensor is subtracted too,
  until a phase reading taken 20 seconds later: the phase sensors may not show the house without it yet. A start at that
  moment therefore begins lower and rises 2 A a minute. If less than the least charging power is left, the battery starts
  as soon as that reading shows the room, not first a minute later.

| Attribute | Content |
|---|---|
| `reason` | `off`, `no_measurement`, `below_minimum`, `limited` (below the max charging power), `full` or `error` |
| `source` | `site` (BattMind's main fuse) |
| `phases` | the phases the battery charges on |
| `slack` | the room on the tightest phase now (A), the cars' share included |
| `cars_share` | what Cable Juice Planner's cars hand to the batteries per phase (A), see below |
| `batteries` | the BattMind batteries behind the main fuse |
| `max_power`, `min_power` | the max charging power and the least charging power (W) |

### Several batteries

Every battery behind the main fuse is calculated together with the others, so their limits together fit the room on
every phase:

- **The room is split by charge power** while the batteries want more than there is: a 10 kW and a 5 kW battery get
  2 : 1. A battery that wants less (it is nearly full and does not take what it was given for a minute) keeps a little
  more than it takes, never less than its least charging power, and the rest goes to the others.
- **A battery that started first gives way:** when another battery starts, the first is lowered to its part at once,
  and the second starts with what is free (once the room the first gave back shows: at the next reading when the first
  one's power shows it follows the cut, else 20 seconds after the cut) and rises in steps as the meter shows the room.
- **What another battery was given and does not take yet counts as taken**, and so does what its discharge hides from
  the meter (its max discharge power while its power sensor has no reading): missing data is never room. A start or a
  raise also counts as taken until a phase reading taken 20 seconds after it has come, even when the battery's own power
  sensor already shows it: a slow meter does not give the same room twice. That keeps the other batteries' starts and
  raises back; a limit they already have is not lowered for it (a fast meter shows the start at once, while the
  battery's own power sensor may still show nothing; counting it twice would stop them for nothing). So a house load
  that comes within those 20 seconds, before a slow meter shows the start, is lowered only once the meter shows it, by
  at most that start, as with one battery. A battery that stops (or is lowered) before the meter shows its start still
  counts with all of it until the meter shows it. A battery charging from the grid with at least its least charging power
  whose power sensor has no number for a moment counts with its last reading for up to a minute for the split and the
  limits the others have (so they don't stop); no battery starts or raises on it. The phase sensors should show a change
  within 20 seconds, with the time of the measurement (a smoothed sensor shows a start late). A battery's own power sensor
  may be later (up to two minutes, e.g. an inverter polled every 30-60 seconds): until it shows a start or a raise, what
  the battery was given counts as taken for the split and as shown for the limits the others have. A battery's power
  reading is trusted for up to five minutes after the sensor last reported: a battery that takes less between two
  readings (its inverter lowers on its own) frees room the others may get at once, and if it takes more again before its
  next reading the main fuse can be exceeded, by up to what it had stopped taking, until the meter shows it and every
  battery is lowered. Use a power sensor that reports at least every few seconds, not one polled minutes apart.
- **When a battery's power sensor and the phase sensors are out of step,** the start or raise of another battery counts on
  the least room of the two: a battery that charges from the grid with more, or no longer discharges, by its own sensor
  counts as load until a phase reading taken 20 seconds later (not what a battery takes from the sun: the meter never shows
  that as load). One that was lowered and did not take all of its limit counts with at least
  what it left unused before, until its sensor has reported 20 seconds after that (at most two minutes).
- **A limit at its part stays** while the part moves less than 0.5 A (the house's small changes don't move it).
- **When the parts are below the least charging powers,** the battery that needs the most current for its least
  charging power waits (of batteries alike, the smallest) and the others share the room. So does a battery that starts
  but cannot reach its least charging power now (the room is taken, or it would start with the cars' current, of which a
  start takes at most 2 A): the others may raise meanwhile.
- **Lowering is not shared:** on a phase over the fuse every battery lowers by all of the excess (safe rather than
  exact); the raises bring the rest back, 2 A a minute. Starts and raises of all the batteries together add at most 2 A
  per phase; while a battery starts, the 2 A are its own (the others don't raise meanwhile), so it can start with the
  cars' current.

With one battery nothing of this section applies: its limit is calculated as described above.

### In the blueprint

While BattMind's action is *Charge from grid*, the blueprint sends the action again each time the limit changes,
so the inverter follows it (at most once a minute upwards, at once downwards). When the limit is 0 or the sensor is
unavailable, it runs *Solar charging only* instead (*Discharge allowed* when that field is empty), and *Charge from
grid* again when there is room. Without the sensor chosen, *Charge from grid* runs as before, and
`grid_charge_power` has no value.

Other actions don't use the limit, and nothing is sent again for them when it changes. A reload of the automations
(saving any automation) sends *Charge from grid* again with the limit of now, also without a repeat.

### Limits of the protection

- It is reactive: it lowers the power when the meter shows a phase over the fuse minus the margin, it does not foresee
  a load. Keep a margin that covers the largest load that comes on at once for the few seconds until the next reading.
- What only the meter shows can't be told from the house. A battery that begins to discharge between two reports of its
  power sensor looks like a house that takes less, and so does a car that draws less for a moment before its charger's sensor
  shows it: the room is given to another battery, and when the discharge ends or the car takes its current back, the phase is
  over the fuse until the next reading. Use power sensors that report at least every few seconds.
- A phase sensor that reports only when its value changes looks old while it stands still. What a battery or a car began to
  take then counts as not shown until it moves (at most 5 minutes, then it is no measurement): a battery may start lower or
  later, never higher.
- The first limit relies on the sign of the battery power. When BattMind finds that the sign is [wrong or missing](faq-troubleshooting.md#repairs),
  it counts the power as unknown: a start keeps room for the full discharging power, and the limit is not raised. The battery may then
  charge more slowly, or not at all, until the sensor or the setting is corrected. Until it is found (the battery must have charged and discharged for some clear hours), the first limit can be too
  high by what the battery discharges, until the next reading.
- A raise needs the battery to take about what it was given. A hybrid inverter whose battery sensor also counts the
  solar charging passes that check while it takes less from the grid, so the limit can climb, and when a cloud comes the
  phase is over the fuse until the next cut. If that is your setup, keep the margin larger, or the max charging power
  lower.
- An hour of *Charge from grid* in which the battery did not charge, and the fuse left room (a limit above 0) for less
  than three quarters of the hour, is skipped in the plan check, not counted as *not followed*: the automation did what it
  should. A limit of 0 because a phase sensor has no reading still counts as *not followed*. See
  [Does the battery follow the action?](actions.md#does-the-battery-follow-the-action). The time is counted from the
  last start of Home Assistant or reload of BattMind.

## Together with Cable Juice Planner

The main fuse belongs to the house, so BattMind's main fuse is the one that counts: while it is protected, Cable
Juice Planner's
[shared grid connection](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/docs/load-balancing.md#home-battery-battmind)
uses its main fuse, margin, voltage, phase sensors and island fields instead of its own, leaves those fields out of its page and
says so in a repair. When BattMind's main fuse is turned off, disabled or deleted, Cable Juice Planner uses its own
settings again. **Home battery priority** on BattMind's main fuse decides whether the batteries or the cars get the
current first:

- **Home battery first** (the default): the current that charging cars draw, up to what Cable Juice Planner gave them,
  counts as room for the battery, but not the current a car was given a moment ago (under 2 minutes) and does not
  draw yet (what another car draws does not cancel that). When the battery takes it, the phase can go above the fuse less the margin, and Cable Juice Planner
  limits the last charging car at once (it checks against the fuse less the margin, like BattMind). The battery takes
  the cars' current by at most 2 A per phase a minute, also when it starts, so a phase can briefly be above the main
  fuse less the margin. The protection is reactive, so it can't promise that a phase never goes above it: keep a margin
  of a few amps. With a least charging power above 2 A per
  phase (e.g. the default 500 W on one phase, 2.2 A), the battery only starts when the free room plus 2 A reaches it.
- **Urgent cars first, then the home battery:** a car below its daily minimum or with a trip soon keeps the room it
  asks for, the other cars give theirs to the battery (on a phase where more than 0.5 A is kept free for such a car,
  the battery gets none of the other cars' current).
- **Cars first:** the battery gets only what is left, and leaves room for what a car's plan asks for but does not
  draw yet (also a car that was stopped for lack of room).

No battery takes more of the cars' current while a phase is above the fuse less the margin: Cable Juice Planner has not
limited the car for the last raise yet. What another battery discharges is not counted there (the phase sensors show less for
as long as it lasts), unless that battery is told to charge or its power is not known. When such a discharge stops at once, the
phase is over the fuse less the margin by as much, until the next reading lowers the battery and the car.

The charger's own power sensor often shows a car before the phase sensors do. What a car began to draw therefore counts as
load for the batteries' starts and raises until a phase reading taken 20 seconds later, whatever the priority. A limit a battery
already has is not lowered for it: only what the meter shows does that. After a restart of Home Assistant or a reload of BattMind
nobody knows what the cars drew a moment before, so with Cable Juice Planner no battery starts until a reading taken 20 seconds
later. Nor does BattMind then see a discharge of the battery itself that ended just before the restart: for the few seconds until the
phase sensors show it, the battery can start with that much too much.

While Cable Juice Planner's grid connection or one of its cars is loaded, reloaded or tried again after a failed start, and while
Home Assistant itself starts, no battery starts or raises its limit, and not until a reading taken 20 seconds after its share came
back. This lasts at most 5 minutes from when it began (as long as Home Assistant's own start waits for an integration), also when
it is tried again and again (each reload that you start yourself begins it anew): after that BattMind goes by the phase sensors alone, as without Cable Juice Planner. An entry that
is disabled or whose start failed for good holds nothing back.

Cable Juice Planner gives no share while any of the phase sensors has no reading, also one the battery is not on. When the share
comes back, a battery only starts or raises at once if Cable Juice Planner told what each car draws all the while, and
neither the cars nor what they are given changed. In that case the room that a car ahead of the battery waits for is
kept free as well while the share is gone, for at most 5 minutes. Otherwise (always with an older Cable Juice Planner) it waits for a reading
taken 20 seconds after the share came back. A phase sensor that drops out more often than about every half minute can then keep a
battery from starting or raising at all: repair the sensor.

An older Cable Juice Planner does not tell what each car draws, and a newer one leaves out a car whose draw is not known
(its charger's power sensor is unavailable). Its share for the batteries is used then: a car whose draw goes up and down counts
with its largest rise of the last moments, and one car that stops can hide another that begins.

A car only counts with a fresh reading of its own charging power sensor. A car outside Cable Juice Planner's phase
sensors is not in what BattMind measures, so room for it is kept: all it wants when it is ahead of the battery, what
it draws above what it was given when it is behind.
With an older Cable Juice Planner that doesn't tell BattMind the cars' share, the battery takes no current from cars
that are charging. With several batteries the cars' share counts for each of them, and what they take of it together
is at most 2 A per phase a minute.

## Together with flexible loads

A [flexible load](flexible-load.md) is not counted unless its **Wait for room under the main fuse** is on. Then it starts only
when its phases have room, and it is the last to give way when a phase is overloaded: first the batteries' charging, then
Cable Juice Planner's cars, then the loads. See [Under the main fuse](flexible-load.md#under-the-main-fuse).

For the batteries it means that a start or a raise leaves room for a load that was just started or is paused for a moment. A
limit a battery already has is not lowered for it: only what the meter shows does that. With no such load, nothing changes.

## Per inverter

Use `{{ grid_charge_power }}` (W) where *Charge from grid* sets the charge power from the grid. The other actions
stay as they are.

**Huawei Solar** ([page](inverters/huawei.md)): the grid charge power and the forcible charge.

```yaml
- action: number.set_value
  target:
    entity_id: number.batteries_grid_charge_maximum_power
  data:
    value: "{{ grid_charge_power }}"
- action: huawei_solar.forcible_charge
  data:
    device_id: YOUR_BATTERY_DEVICE_ID
    duration: 120
    power: "{{ grid_charge_power }}"
```

**SolarEdge** ([page](inverters/solaredge.md)): `number.solaredge_i1_storage_charge_limit` gets
`"{{ grid_charge_power }}"` instead of `5000`.

**Sofar** ([page](inverters/sofar-solarman.md)): both `number.sofar_passive_maximum_battery_power` and
`number.sofar_passive_minimum_battery_power` get `"{{ grid_charge_power }}"`.

**Deye** ([page](inverters/deye-solarman.md)): the grid charging current is in ampere on the battery's side, so divide
by the battery voltage, e.g. 51 V:

```yaml
- action: number.set_value
  target:
    entity_id: number.deye_battery_grid_charging_current
  data:
    value: "{{ (grid_charge_power / 51) | int }}"
```

**Victron** ([page](inverters/victron-gx.md#charge-from-grid)): don't use the limit there. The grid setpoint is the
whole grid power, the house and a car included, and ESS gives the battery what is left, so set the setpoint from the
fuse as the page describes.

None of these are tested with the limit on an inverter. Check that the battery's power follows the sensor before you
rely on it.

<!-- {% endraw %} -->
