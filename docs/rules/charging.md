# Charging from the grid

These rules decide when the battery charges from the grid. All of them:

- only charge what can be **used or sold with profit** after loss and wear (see
  [the cost of a kWh from the battery](../how-it-works.md#the-cost-of-a-kwh-from-the-battery))
- follow the [profit requirements](selling.md#profit-requirements)
- leave room for the **solar surplus** – grid charging never takes charge power or battery room the sun
  will use, unless that solar is sold for more than the grid kWh costs

The [full charge](#-full-charge) is the exception to the first two: it charges for the battery's health,
not for profit, so it ignores *Min. profit per kWh*. The [battery level target](#-battery-level-target) is the other one:
it charges because you asked for a level at a time. The third is an [hour you choose](#-choose-an-hour) to charge in. The
[quiet hours](#-quiet-hours) work the other way round: they keep hours free of charging from the grid.

With the [whole period optimisation](optimizer.md) on, the switches decide which kinds of charging the
optimisation may use. The optimisation also values the energy left in the battery at the end of the period,
so it can charge for energy that is only used after the period (see
[Whole period optimisation](optimizer.md#what-it-does)).

The examples below use 10 % loss and 0.10 kr/kWh wear: a grid kWh at price *p* costs `p × 1.11 + 0.10` out
of the battery.

<p align="center">
  <img src="../images/settings-charging-from-grid.png" alt="The charging settings: Charging: cheapest hours, Charging: other rules and Charging: full charge" width="760">
</p>

---

## 💸 Cheapest periods

**Switch:** *Charging: Cheapest periods planner* · **Numbers:** *Cheap price periods* (default 2),
*Increase for cheap periods* (default 0.10 kr), *Increase for cheapest price* (default 0.50 kr)

Charges the battery in the day's cheapest periods for the day's consumption.

1. In the day's prices (for the coming days also from 18:00 the evening before) BattMind finds the
   **cheap price periods**: the lowest points of the price curve, e.g. the night and the middle of the day.
2. A period is extended with the following hours that cost at most **increase for cheap periods** more than
   the lowest point. Charging is planned backwards from the end of the period.
3. Hours that cost more than **increase for cheapest price** above the day's cheapest hour are never used.
4. The amount is the day's forecast consumption minus the highest level the battery already reaches – and
   at most what can be used with profit in the following hours of the day that have no solar.

With 15-minute prices the cheap periods and their extension use the price of each hour (the average of its
quarters), so the rule picks the same hours as on hourly prices. Inside an hour it charges in the cheapest quarters
first, each at its own price, and never in a quarter that has ended. The limit of step 3 is checked for every quarter
against the cheapest hour: a quarter more than *increase for cheapest price* above it is left out.

**Example:** the night costs 0.80 kr/kWh, the evening 2.20 kr/kWh. A kWh from the night costs
0.80 × 1.11 + 0.10 = 0.99 kr out of the battery and saves 2.20 kr in the evening: 1.21 kr profit per kWh.
The battery is charged in the night for the evening's consumption.

### Fill up during cheapest period

**Switch:** *Charging: Fill up during cheapest period*

The target is the max. level instead of the day's consumption. The energy still has to be usable with
profit, so the battery is only filled when the coming hours need it.

---

## 🔥 Most expensive periods

**Switch:** *Charging: Most expensive periods planner*

Goes through the day's hours from the most expensive (price × consumption) down. For each hour, the part
of the consumption the battery doesn't cover in the current plan is charged in the cheapest hour before it,
if the price difference pays for loss and wear. The battery is then allowed to discharge in the expensive
hour.

Use it together with *Cheapest periods*: the cheapest periods fill the battery, and this rule tops up for
the expensive hours the battery wouldn't reach.

---

## 🩹 Required before max level

**Switch:** *Charging: Required before max level planner*

On a sunny day the battery often runs low in the morning and is filled by the sun at noon. This rule
charges only the little that is missing until the battery reaches its highest level of the day, in the
cheapest hour before it is needed, when that pays.

**Example:** the battery reaches 15 % at 06:00 and the sun fills it from 10:00. The house uses 1.5 kWh from
07:00 to 09:00 at 2.00 kr/kWh, and the battery has nothing left for it. BattMind charges 1.5 kWh at 03:00
at 0.70 kr/kWh – and no more, so the sun still has room.

---

## 🎁 Negative prices

**Switch:** *Charging: Negative prices*

When you are paid to use power, charging pays even if the kWh are never used. The price has to be so low
that the loss and the wear are covered:

`price × (1 + loss part) + wear ≤ −0.01`

**Min. profit per kWh** doesn't apply here: it is for kWh out of the battery, and this charge pays
without them.

With 10 % loss and 0.10 kr wear, the price has to be below about **−0.10 kr/kWh**. The battery is then
filled as far as possible – also when it pushes solar out, as long as that solar is sold for more than the
grid kWh costs.

---

## 🔁 Buy to sell

**Switch:** *Charging: Buy to sell*

Charges cheaply from the grid only to sell the kWh again later. For each sell period, from the most
expensive down, BattMind pairs it with the cheapest earlier buy hour:

- `sell price − (buy price + loss + wear) ≥ min. profit per kWh` (at least 0.01)
- at least **min. kWh for export** is sold, and the sale earns at least **min. total profit**
- the kWh fit in the battery until the sale, and the sell hour has no solar surplus and isn't excluded
- in an hour where the battery was held back (no reserve for the house), the house takes its share of the
  discharge rate, so the sale shown in the plan is only the rest of the rate

**Example:** buy at 0.50, sell at 1.50 kr/kWh. A kWh costs 0.50 × 1.11 + 0.10 = 0.66 kr out of the battery
and earns 1.50 kr: 0.84 kr profit per kWh.

> [!NOTE]
> In Denmark the sell price is the spot price without tariffs and taxes, while the buy price includes them.
> So the sell price is usually much lower than the buy price, and this rule only plans something on days
> with a very big price difference.

---

## 💯 Full charge

**Number:** *Recommended full charge every* (days, `number.<prefix>_full_charge_recommended`, 0–60,
default 0 = off) · **Sensor:** *Last full charge* (`sensor.<prefix>_last_full_charge`)

There is no switch: the number turns the rule on and off.

Some LFP home batteries need a full charge now and then, so the battery management system can calibrate
and balance the cells. Set the number to how often the battery maker recommends it. The target is the
configured **Maximum level**: if your battery needs 100 %, set the maximum level to 100 %.

- **The battery counts as full** when it reaches its maximum level minus 1 %. The moment is stored in
  `sensor.<prefix>_last_full_charge` straight away, without a hold time. It is recorded while the number is
  0 too, and a full charge that the sun reaches on its own counts.
- **The first time**, when nothing is recorded yet, BattMind looks back in the battery level history (about
  the last 2 days). If it finds nothing, the battery counts as a day overdue, never as just charged.
- **When more days than the number have passed**, BattMind plans a grid charge up towards the maximum level
  (both the rules and the optimisation do; the battery counts as full at the maximum level minus 1 %, as
  above) in the cheapest hours before the end of tomorrow. The deadline rolls: when the full charge is already a day overdue, it is the end of today.
- **It waits until the deadline's prices are known.** With a deadline at the end of tomorrow, that is
  tomorrow's prices. Before that, it plans nothing and doesn't mention it.
- **It ignores min. profit per kWh**, like [negative prices](#-negative-prices): the charge is for the
  battery's health, not for a later saving. **Solar still goes first:** grid charging doesn't take charge
  power or battery room that the sun fills before the deadline, and solar charging is not blocked before the
  plan has reached the full charge (after that, the plan may block it again).
- **If the battery can't reach the maximum level before the deadline** (for example too little charge power
  or too little time), the overview says so and the full charge is dropped.
- **With grid charging [unsupported](../actions.md#when-the-inverter-cant-run-an-action)** the full charge
  is simply off: nothing is planned, nothing is dropped, and the dashboard hides the number and the sensor.
- The deadline has to be inside the plan (*Days to plan*): with a plan of 1 day, it only plans a full charge
  that is already a day overdue (deadline today). It is not part of the
  [what-if simulator](../what-if-simulator.md).

---

## ⏰ Battery level target

**Switch:** *Battery level target* (`switch.<prefix>_level_target`, default off) · **Number:** *Target level*
(`number.<prefix>_level_target_percent`, default 80 %) · **Time:** *Ready by* (`time.<prefix>_level_target_time`,
default 07:00)

> [!WARNING]
> BattMind finds the cheapest plan by itself. This setting forces the plan and normally makes it **more expensive**.
> Only use it if you need energy in the battery at a certain time. While it is on, the plan overview shows what it
> costs extra.

While the switch is on, the battery is at the target level or higher at the time you choose, every day. After that the
battery is used freely again. While it is off, the plan is exactly the one without the setting.

- **The level is there before the time, not after it**, also with a time such as 06:50 and with 15-minute prices: only
  the minutes before the time count, and a charge in the hour of the time is put in the price periods before it first.
- **As cheaply as possible.** The sun first when it is enough by then, otherwise the cheapest hours before the time. The
  battery may still be used or sell earlier in the day when that pays, with losses and wear, and the level is still reached.
- **It is not a rule among the others:** the switches of the charging rules don't turn it off. With all of them off,
  BattMind charges up to the target and no further.
- **The limits still count:** the lowest and the highest level, the charge power, a [storm warning](storm.md), a hold, the
  excluded sell hours and a battery that can't charge from the grid (then only the sun and holding the energy help). Energy
  older than the [max. age](discharging.md#-max-age-of-kwh) is only held where the level could not be reached otherwise.
- **A target above the highest level** is the highest level, and the overview says so. **A target that is not above the
  lowest level** changes nothing, and the overview says so. A target below the
  [reserve for the house](selling.md#profit-requirements) still counts: the reserve only holds sales back, the house can use the
  battery below it.
- **If the level can't be reached**, the plan comes as close as it can, and the overview shows the level to expect.
- **A day counts only when the time has a real electricity price**, as with the full charge: never on a price forecast, the
  price history or offline prices. Until then the overview says that it waits.
- **A [full charge](#-full-charge) keeps its own deadline.** Both can be active on the same day.
- **When the clock changes:** a time inside the hour that is missing in spring is due when that hour would begin. In the hour
  that comes twice in autumn, the first one counts.

**What it costs extra.** BattMind makes the plan without the target too and compares the two over the hours of the plan,
in money: what is bought and sold, losses, wear and the value of what is left in the battery at the end. If the plan
reaches the level by itself, it is used unchanged and the overview says that it costs nothing extra. If the comparison
can't be made, the overview says that the cost is not known. When the rules control the battery, their plan is compared
the same way. With 15-minute prices, the cost counts the prices of the periods the charge is put in to be ready before the time; a charge in any other hour counts at that hour's average price, so the cost can be a little off. The cost is never shown below 0: a plan that ends up a little cheaper is shown as no extra cost.

Good to know:

- The plan is made in whole hours and is made again at every *Planning interval* and when the time has passed. Until then,
  the overview can show the rest of the hour of the time as held.
- The [main fuse limit](../main-fuse.md) is not known in advance. When it holds the charging back, the plan is made again from
  the level the battery really has, and the rest is moved to the hours that are left. If the charge was planned in the last
  hours before the time, there may be too little time left. What the fuse held back in those hours is then missing: a 10 kWh
  battery that was to charge at 5 kW in the last two hours and only gets half of it, ends almost 50 percentage points under
  the target. As soon as the plan sees it, the overview shows the level to expect.
- A solar forecast that is too high has the same effect when it fails late: the plan counted on sun that did not come, and there
  may be too little time left to buy the rest.
- BattMind does not add an extra hour by itself. Set the time an hour or two earlier if the house often uses most of the fuse at
  night, or if you must be able to rely on the level on a day with uncertain sun.
- With *Use midnight battery level* on, each day is planned on its own: the evening before only brings what the next day can't
  charge itself.
- It is not part of the [what-if simulator](../what-if-simulator.md), and the
  [hindsight score](../dashboard-analysis.md#hindsight-score) compares with the best plan without a target, so the score can
  be lower while it is on.

---

## 🤫 Quiet hours

**Switches:** *Quiet hours* (`switch.<prefix>_quiet_hours`, default off) and *Charge anyway when needed*
(`switch.<prefix>_quiet_hours_charge_when_needed`, default on) · **Times:** *Quiet hours from* and *Quiet hours to*
(`time.<prefix>_quiet_hours_start` and `_end`, default 17:00 to 21:00)

17:00 to 21:00 is only a starting point, typically the expensive hours of the evening: set the hours you want yourself.

In the quiet hours nothing is charged from the grid, by any rule or by the [whole period optimisation](optimizer.md). The plan
uses the other hours, and a charge that is running stops when the quiet hours begin. While the switch is off, the plan is exactly
the one without the setting.

- **Whole hours.** The plan has one action per hour, so an hour the times only touch is quiet in full: 22:30 to 06:15 is quiet from
  22:00 to 07:00. The quiet hours can go past midnight. The same time in both means no quiet hours, never the whole day.
- **The sun still charges the battery.** In a quiet hour the action is never `grid_charging`; the actions that let the sun charge are
  the inverter's own solar modes, which BattMind doesn't top up from the grid.
- **Discharging is not changed.** The battery is used in the house and sells as usual in the quiet hours.
- **Charge anyway when needed** is for the [battery level target](#-battery-level-target): when the level would not be reached without
  them, as few quiet hours as possible are used, the cheapest first, and only for the target. BattMind counts on a little less than
  the usual charge power here, so a battery that charges slower than planned still gets there, and a quiet hour that is in use is not
  given up halfway for a dearer one. When the switch is off, the quiet hours are kept. The overview then says that the level will not be reached, and you get one push notification about it (the category
  *Problems*), not one at every plan.
- **A [storm warning](storm.md) comes first:** it uses the quiet hours it needs, whatever the switches say.
- **A [full charge](#-full-charge) never uses a quiet hour.** It takes the cheapest of the other hours before its deadline.
- **If the calculation fails** while the grid charges, the charge ends at the first failure in a quiet hour the plan did not need, and
  not at the second as in other hours.
- **When the clock changes:** the quiet hours follow the clock on the wall. The hour that comes twice in autumn is quiet both times.

---

## 👆 Choose an hour

**Entities:** *Chosen hour* (`select.<prefix>_chosen_hour`), *Choice for the hour* (`select.<prefix>_chosen_hour_action`), *Use the
choice for the hour* (`button.<prefix>_apply_chosen_hour`) and *Remove all chosen hours* (`button.<prefix>_clear_chosen_hours`) ·
**Action:** [`battmind.choose_hours`](../actions.md#choose-the-hours-to-charge-in)

You can decide about one hour of the plan yourself. The rest of the plan is worked out around it.

| Choice | What happens in the hour |
|---|---|
| **Charge** | The battery charges from the grid at its usual power, whatever the price and *Min. profit per kWh* say. What it charges counts, so the plan buys less in other hours |
| **Do not charge from the grid** | Nothing is bought for the battery, not even for the battery level target. The energy is bought in other hours when that pays. The sun still charges the battery |
| **Automatic** | Takes the choice away: the plan decides |

- **The limits come first:** the [main fuse](../main-fuse.md), the highest level, the charge power, the temperature stop and a battery
  that can't charge from the grid. A choice that can't be followed does nothing, and the overview and the dashboard say why (for
  example *the battery is full*, or for the hour going on that the main fuse has no room or the temperature stops it). A full battery is
  held for the hour: its energy is not used meanwhile, so it doesn't charge and discharge in turns.
- **There is room for it:** charging from the grid before the hour doesn't fill the room the hour needs, also when it is cheaper. Only a
  storm warning, the battery level target and a full charge that is due may. The sun fills the battery as usual. In every calculation
  the hour has its real price, so the battery is only sold from before it when that pays. The optimiser also keeps energy the house
  would else use before an expensive chosen hour; without the optimiser the house uses the battery as usual.
- **The order when they disagree:** the limits, a storm warning, your choice for the hour, the quiet hours, and then the battery level
  target, the prices and the other rules.
- **A choice ends with its hour.** It is kept over a restart, and only hours of the plan can be chosen.
- **If the battery level target is missed** because of an hour you have closed, the overview says so and you get one push
  notification.
- **An hour without a known price** can be chosen too. It is charged, and its cost is shown as unknown, never as 0. Its kWh are left out
  of the price of the energy in the battery. The bill of the plan can only estimate them, at the average price of the plan: such
  amounts have a ≈, and a line under the table says how many kWh it is.
- **What it costs is real money** in the plan, the history and the savings, also when the hour was a dear one. The
  [hindsight score](../dashboard-analysis.md#hindsight-score) compares with the best plan without quiet hours and choices, so the score
  can be lower on those days. The [what-if simulator](../what-if-simulator.md) has neither.
- **When the clock changes:** the hour that comes twice in autumn is two hours, shown with their offset from UTC, and each has its own
  choice. The plan has one place for the two, so the second one is planned when the first is over.
