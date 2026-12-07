# Selling

These rules sell energy from the battery to the grid (`force_discharge`). A sale always runs in the most
expensive sell periods (15 minutes with 15-minute prices), and the battery covers the house first in that
period.

See also [Buy to sell](charging.md#-buy-to-sell) (charge only to sell) and [Before the sun](discharging.md#-before-the-sun)
(sell before the sun fills the battery).

<p align="center">
  <img src="../images/settings-selling.png" alt="The Selling settings" width="380">
</p>

---

## Profit requirements

**Reserve for the house (not sold)** is a separate battery level that BattMind does not plan to export below.
Normal self-consumption may still use this reserve down to the battery's minimum level. It holds for every rule
that sells: [Buy to sell](charging.md#-buy-to-sell) is not planned for a sale in an hour where the battery is
expected to be under the reserve, and with 100 % nothing is sold from the battery. With a reserve the selling
rules also leave the hours alone where another rule holds the battery back (Profit only, Prioritise): selling there
would let the house use the battery afterwards and take it under the reserve. Without a reserve a sale wins over
the hold.

**Larger reserve when the forecast is often off** (a switch next to the reserve, off by default) makes the reserve
grow by what the consumption forecast has usually missed. BattMind takes the forecast house use of the next 12
hours that the sun does not cover, and adds how far the forecast type in use was off over the last days: its error as
a share of the use, at least 20 % and at most 100 % (fewer than 7 measured days count as 20 %, never as nothing). The 12 hours
run from now: what is left of this hour, whole hours, and the part of the last one that makes up 12. An hour with no forecast at
all (a new installation) adds nothing, and the attribute says the need is incomplete.
**Example:** the house is expected to use 4.8 kWh in the next 12 hours and the forecast is typically 25 % off, so
1.2 kWh is held back, about 9 % of a 13.5 kWh battery on top of its minimum level. The reserve is the larger of this
and **Reserve for the house**. It only holds back sales, like the number: the plan never buys power to fill it, and
the house may always use the energy. One level holds for the whole plan; it is worked out from the next 12 hours and
made again when the hour or the measurements change. With the switch on the reserve is above the minimum level, so the selling rules also leave the hours alone
where another rule holds the battery back (see above). The [What-if simulator](../what-if-simulator.md) and the
[score](../dashboard-analysis.md) use only your own number, so the score shows what the extra safety cost. The
attribute `usage_reserve` of the action sensor shows the level, the share and where it comes from.

**Numbers:** *Min. profit per kWh*, *Min. total profit*, *Minimum excess kWh for export* · **Text:** *Exclude selling hours*

They apply to **every** charge, discharge and sale rule, and to the [whole period optimisation](optimizer.md).
In the optimisation they steer the choice inside the period; the energy left in the battery at the end of
the period is valued separately (see [Whole period optimisation](optimizer.md#what-it-does)).

<p align="center">
  <img src="../images/settings-profit-requirements.png" alt="The Profit requirements settings" width="380">
</p>

| Setting | Default | Meaning |
|---|---|---|
| Min. profit per kWh | 0.00 kr | every kWh out of the battery (used in the house or sold) has to earn at least this per kWh after loss and wear; grid charging is only planned when that discharge pays. A sale always has to earn at least 0.01 more than using the energy |
| Min. total profit | 0.00 kr | a sale to the grid has to earn at least this in total per hour (split over the hour's price periods): the sell price minus what the kWh cost in the battery (incl. loss and wear), the profit shown in the plan. It does not apply to charging or to the house's own consumption. Selling [old energy](discharging.md#-max-age-of-kwh) is compared with using it instead (its cost is already paid), and the [whole period optimisation](optimizer.md) uses it as a cost per hour with a sale |
| Min. excess kWh for export | 0.2 kWh | the smallest amount sold per hour (split over the hour's price periods) |
| Exclude selling hours | empty | hours where nothing is sold, e.g. `17,18,19` |
| Reserve for the house (not sold) | 0% | BattMind stops forced export at this level; normal self-consumption may still use it |
| Larger reserve when the forecast is often off | off | the reserve grows by what the consumption forecast usually misses over the next 12 hours of house use; it only holds back sales |

> [!TIP]
> Raise **min. profit per kWh** (e.g. 0.10–0.30 kr) if the battery cycles a lot for small gains. Each cycle
> wears the battery, and the forecasts are never exact – a margin protects against plans that only pay on
> paper.

---

## 🤑 Maximise profit

**Switch:** *Discharging: Maximise profit*

Sells battery energy in the most expensive sell periods when that pays more than using it in the house.

The sold kWh are missing later, so the house has to buy them from the grid in the hours the battery would
otherwise have covered. BattMind takes the **cheapest** of those hours – but only hours in the same
discharge period, i.e. before the battery is full or charged from the grid again (otherwise the sold
energy would be replaced by solar or by a charge anyway). A sale has to:

- beat that buy price by **min. profit per kWh** (at least 0.01)
- cover what the energy in the battery cost (incl. loss and wear)
- sell at least **min. kWh for export** and earn **min. total profit**
- never leave the battery short in a later hour
- never end the sale hour under the **reserve for the house** (kWh the house has already used under it count)

**Example:** at 18:00 the sell price is 2.10 kr/kWh. The battery would otherwise cover the house at 22:00,
where the buy price is 1.30 kr/kWh. Selling 1 kWh at 18:00 and buying it at 22:00 earns 0.80 kr.

In the plan, this rule's sale lists the hours where the house buys the sold kWh instead (the cheapest ones, as above)
and the gain compared with using the energy. With the [whole period optimisation](optimizer.md#how-it-relates-to-the-rules)
(the default) a sale shows what the sold kWh would be worth used in the house instead and the gain compared with that:
it is set against the most expensive hours where the house buys from the grid before the battery is refilled.

---

## 📤 Sell excess kWh

**Switch:** *Discharging: Sell excess kWh*

Sells the energy that won't be used before the battery is empty or full again.

BattMind finds the lowest level the battery reaches until it is charged again (by solar or the grid) – also
on the following days, with a big battery or a low consumption. Everything above the min. level at that
point is **excess**. It is sold in the most expensive sell periods from now until that point (at least
until the morning), when each sale covers the battery's cost plus **min. profit per kWh**.

The most expensive periods are sold first, so a sale placed afterwards can lie before one already placed. It
takes the battery lower in that later hour too: no sale may leave the battery under the **reserve for the
house** at the end of its own hour or of any hour up to the last sale already planned before the lowest
point (by this rule or another, also on an earlier day).

**Example:** a 10 kWh battery with 10 % min. level never gets below 40 % before the sun fills it again
tomorrow. That leaves 30 % = 3 kWh (2.8 kWh after loss) that can be sold tonight without the house missing
anything.

---

## Use midnight battery level

**Switch:** *Use midnight battery level* – off by default

By default, the rules and the optimisation look at the whole plan: energy saved tonight may be used
tomorrow. With this switch on, they only look until midnight. The battery is then planned to be used or
sold the same day, and each day is optimised on its own.

Turn it on if the price forecast for the next days is unreliable and you would rather use the energy today.
