# Whole period optimisation

**Switch:** *Control the battery with the whole period optimisation* (`switch.<prefix>_optimizer_control`) – on by default.

<p align="center">
  <img src="../images/settings-control.png" alt="The Plan settings: Control with the whole period optimisation, Forecasts with the forecast type and the price and solar forecast corrections, and Battery with battery efficiency, charging power by battery level and measured capacity" width="760">
</p>

## What it does

The rules decide one thing at a time: first what to charge, then what to sell. Each rule is sensible on its
own, but they can't see each other's consequences – a sale may make a charge later necessary, which costs
more than the sale earned.

The optimisation looks at the **whole plan at once** (days to plan, default 7). For every hour it picks one
of the five [actions](../actions.md), so the total electricity bill of the period is as low as possible:

| Action | In the model |
|---|---|
| `discharge_allowed` | solar charges the battery, and without solar the battery covers the house |
| `force_solar_only_charging` | solar charges the battery, the house uses the grid – the energy is saved |
| `grid_charging` | the battery charges from the grid (25, 50, 75 or 100 % of the hour's charge) on top of solar; with 15-minute prices in the hour's cheapest quarters that have not ended |
| `force_discharge` | the battery covers the house and sells the rest (25–100 % of the hour) |
| `blocked_solar_charge` | the solar surplus is sold instead of charging the battery |

The calculation includes the charge and discharge power, the min./max. level, the loss, the wear, the buy
and sell prices per hour, the forecast consumption and solar surplus, and the
[profit requirements](selling.md#profit-requirements). With *Count standby use in the plan* on, it also
includes the battery system's [measured standby use](../dashboard-analysis.md#measured-standby-use) every hour,
except the part a measured efficiency curve already holds (off by default); it then plans no grid charge into less than about 0.1 kWh of room (the plan never runs a smaller
charge), except to reach a full charge.

The energy left in the battery at the end of the period is valued at the average buy price (after wear
and min. profit). Without that, the cheapest plan would always empty the battery in the last hours.

> [!NOTE]
> Because the leftover energy has a value, the optimisation can charge for energy that is only used **after**
> the period: on paper the charge pays through the value of the kWh left at the end. The
> [profit requirements](selling.md#profit-requirements) steer the choices inside the period, but they
> cannot prove that every kWh left at the end is later used with profit. The plan is recalculated at every
> interval and the period moves on, so the energy is normally used in a later plan.

## How it relates to the rules

The rules still run, also when the optimisation controls the battery:

- **Every action is explained as a rule.** A charge followed by a sale is shown as *Buy to sell*, a charge
  before the sun fills the battery as *Required before max level*, an hour held back for a more expensive
  hour as *Prioritise by energy cost*, one held back without such an hour as *Profit only* and so on – with the same emojis as the rules, and with the hour the energy is for.
- **A sale is compared with using the energy.** A sale instead of using (🤑) and a sale of energy bought cheaply
  earlier (🔁 *Selling energy bought cheaply*, not *Selling before cheap charging*) also show what the sold kWh would
  be worth used in the house instead, and the gain compared with that. The sold kWh are set against the most expensive
  hours where the house buys from the grid, until the battery is charged from the grid or filled by the sun again.
  Two sales never count the same kWh of use: the sale with the lowest sell price gets the most expensive hours. The
  gain can be negative. If those hours can't take all the sold kWh, the sale shows no numbers.
- **The rule switches decide what the optimisation may do.** If the rule an action corresponds to is
  switched off, that action is forbidden in that hour, and the period is optimised again. A forbidden action
  often moves to the next best hour, which is forbidden in the next round, so this can take many rounds (up
  to 40).
- **The rules are the fallback.** If the optimisation fails, or has not settled on a plan that follows the
  switches after its rounds, the rule plan controls the battery. `converged` in `optimizer_shadow_summary` is
  `false` then.

Which switches allow which kind of action:

| The optimisation wants to … | Shown as | Allowed when one of these is on |
|---|---|---|
| charge from the grid for later use | Cheapest periods, Most expensive periods or Required before max level | Cheapest periods, Most expensive periods, Required before max level |
| charge at a price that pays without use (price incl. loss, plus wear, below −0.01) | Negative prices | Negative prices, or one of the three above (a low price that doesn't pay without use is a charge for use) |
| charge until the battery has been full once before the deadline (a [full charge](charging.md#-full-charge) that is due) | Full charge | Always (it has no switch: only the number *Recommended full charge every* turns it on) |
| charge, or hold the energy back, to keep the level of a [storm warning](storm.md) | Storm warning | Always (it has no switch: only choosing a storm warning entity or a weather entity for the wind gusts turns it on) |
| charge, or hold the energy back, to have the [battery level target](charging.md#-battery-level-target) in time | Battery level target | While *Battery level target* is on (no other switch forbids it) |
| charge in an [hour you have chosen](charging.md#-choose-an-hour) | Chosen hour | Always, whatever it costs |
| charge and sell the kWh again | Buy to sell | Buy to sell (off: the sale is forbidden, the charge may still be used in the house) |
| sell energy from the battery | Maximise profit | Maximise profit, Sell excess kWh, Max. age of kWh |
| sell before the sun fills the battery | Before the sun | Before the sun, or one of the three above |
| hold the energy back for a later, more expensive hour | Prioritise by energy cost | Prioritise by energy cost |
| hold the energy back without a more expensive hour later (using it now doesn't pay, the energy is worth more kept) | Profit only | Profit only |
| sell the solar surplus and charge later | Optimise solar charging | Optimise solar charging |

Normal operation (`discharge_allowed`: the battery covers the house) is always allowed. In the
[quiet hours](charging.md#-quiet-hours) and in an hour you have closed, no switch allows a charge from the grid.

## Comparing the two

The overview on the dashboard shows the bill of the period **without the battery** and **with the
battery**, item by item, for the plan that controls the battery:

| Line | Meaning |
|---|---|
| Paid → house / battery | grid kWh bought for the house and for the battery |
| Earned → solar surplus / from battery | solar and battery kWh sold |
| Wear | wear per kWh out of the battery |
| Energy | the value of what is in the battery at the start (without) or the end (with) |
| = Bill | the sum. The difference is what the battery earns in the period |

With a solar production sensor and *Solar charging* on, the overview has a first column headed **🧾** (without solar and battery): the
house's expected consumption (without cars and ignored consumers, as in the forecast) bought from the grid at the buy price, with a ≈ in front
of the figures when an hour without an expected use is set to the average of the others (with less than half of the hours known there is no column). Two rows
below the bill show what the solar panels save (without solar and battery against the column *without the battery*) and what the
two save together (the solar saving plus the profit of the plan). The plan models only the solar *surplus* (an hour
where the sun covers a part of the house counts as an hour without sun), so the solar saving of the plan is a minimum. *Together* is the solar saving plus the profit of the plan, which is after wear. The hours that have passed are compared in
[Solar panels and battery together](../dashboard-analysis.md#solar-panels-and-battery-together) on another basis (the measured hours,
cash before wear), so the two do not give the same figure. The attribute `without_all` in `optimizer_shadow_summary` holds the bill
of the column (`house_kwh`, `house_cost`, `paid`, `bill`, `estimated`).

The attribute `optimizer_shadow_summary` on `sensor.<prefix>_powerwall_action` holds the totals of the
optimised plan (`optimal`), the rule plan (`rules`) and plain self consumption (`self_consumption`), and
`controls` tells whether the optimisation controls the battery. These totals are real money.

The [profit requirements](selling.md#profit-requirements) are not money in the bill, but they steer the
optimisation: it adds *Min. profit per kWh* for every kWh out of the battery and *Min. total profit* for every
hour with a sale to the cost of an action, so it only chooses actions that earn that much. A high requirement
can therefore give an optimal plan that costs more than plain self consumption. The overview shows the
requirements of the plan that controls the battery as **Profit requirements** (a steering figure, not money), and
`requirements` in `optimizer_shadow_summary` holds the figure for all three plans, calculated the same way.

## When to turn it off

Keep it on unless you want the battery to follow the rules exactly, e.g. to understand a rule or because
the price forecast for the coming days is unreliable. With the switch off, the rules control the battery
one after another in a fixed order – see
[When the rules control the battery](../how-it-works.md#when-the-rules-control-the-battery). The
optimisation is still calculated for the comparison.

## Use midnight battery level

With [Use midnight battery level](selling.md#use-midnight-battery-level) on, each day is optimised on its
own until midnight, and the next day starts at the level the day before ends with.
