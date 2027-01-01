# Emojis

BattMind marks every decision with an emoji, so a plan or a history row can be read at a glance. The same
emoji always means the same rule.

## Where they are used

| Where | What the emojis tell |
|---|---|
| `sensor.<prefix>_current_charging_rule` | the rule behind the action right now, e.g. *💸 Charging up to …*. A second line shows the battery's measured power, with the rules of the current hour and ⌛ (an average); under 100 W it says *Idle*, the battery's own standby use |
| The plan in the overview | every row starts with the emoji of its rule – click the row to see the numbers behind it. 📦 joins neighbouring periods with the same rule. The last column (🔋) is the battery level at the end of the row's last hour |
| The hours of a day (overview) | one square per hour, in two rows (00:00-11:59 and 12:00-23:59): 🟩 charging from the grid, 🟧 selling, 🟨 solar charging blocked, 🟦 discharge held back, ⬜ normal use (the battery covers the house, or solar fills it), ⬛ already passed |
| The key figures and the bill of the period (overview) | 💰 the gain compared with no battery, then 📈 charged into the battery from the grid, 📤 sold from the battery and ☀️ charged into the battery from solar; click them to open the full bill; 🚗 the Cable Juice Planner cars' planned charging |
| The solar forecast (overview) | ☀️ the surplus per day, 🌅/🌇 sunrise and sunset, 🌤️ when the sun would fill the battery |
| The charging history | the rules that were active in each hour, and the column headers (📈 charged, 📉 discharged, ⚖️ balance, 💰 savings, 🧾 cost without solar panels and battery, ≈ estimate, ☀️ solar share) and, in the 📈 price column, 🔌 what the discharged energy would have cost without the battery |
| The analysis → *Per rule* | charged and discharged kWh per rule |
| The analysis → *Hindsight score* | what happened in the dearest hours ([The Reason column](dashboard-analysis.md#the-reason-column)): ✅ ⏸ 🔌 ⚠️ ▶️ 💰. These mark what happened, not a rule |
| The emoji explanation (dashboard overview, below the charging history) | `sensor.<prefix>_emoji_description` – the list below in your language |

<details markdown="1">
<summary>Screenshot of the emoji explanation</summary>

<p align="center"><img src="images/emoji-description.png" alt="The emoji explanation on the dashboard" width="380"></p>

</details>

## Charging

| Emoji | Meaning | Rule |
|---|---|---|
| 💸 | Charging during the cheapest periods | [Cheapest periods](rules/charging.md#-cheapest-periods) |
| 🔥 | Charging in cheaper hours for the most expensive periods | [Most expensive periods](rules/charging.md#-most-expensive-periods) |
| 🩹 | Charging what is needed before the maximum battery level is reached | [Required before max level](rules/charging.md#-required-before-max-level) |
| 🎁 | Charging at negative prices | [Negative prices](rules/charging.md#-negative-prices) |
| 🔁 | Bought to sell later | [Buy to sell](rules/charging.md#-buy-to-sell) |
| 🌪️ | Charged or held back to keep the level for a storm warning | [Storm warning](rules/storm.md) |
| 💯 | Full charge to the maximum level, because the battery has not been full for the recommended number of days | [Full charge](rules/charging.md#-full-charge) |
| ⏰ | Charged or held for the battery level target: a level you want at a fixed time every day | [Battery level target](rules/charging.md#-battery-level-target) |
| 👆 | Charged in an hour you have chosen yourself | [Choose an hour](rules/charging.md#-choose-an-hour) |
| 🤫 | The quiet hours, in the plan overview: nothing is charged from the grid | [Quiet hours](rules/charging.md#-quiet-hours) |
| 📈 | Charging (in general, and in the history's headers) | |
| ☀️ | Solar charging / surplus production | [Solar](rules/solar.md) |
| 🌤️ | Maximum charge reached – the rest is solar surplus | [Solar](rules/solar.md) |
| 🎛️ | Solar charging blocked – the surplus is sold | [Optimise solar charging](rules/solar.md#-optimise-solar-charging) |

## Discharging and selling

| Emoji | Meaning | Rule |
|---|---|---|
| 📉 | Discharging (in general) | |
| 🌄 | Discharging before the sun fills the battery | [Before the sun](rules/discharging.md#-before-the-sun) |
| 🚫 | No profit from discharging – the battery's kWh cost is above the price | [Profit only](rules/discharging.md#-profit-only) |
| ⏳ | Saved for the most expensive hours | [Prioritise by energy cost](rules/discharging.md#-prioritise-by-energy-cost) |
| 🤑 | Sold instead of used (pays more) | [Maximise profit](rules/selling.md#-maximise-profit) |
| 📤 | Selling excess kWh | [Sell excess kWh](rules/selling.md#-sell-excess-kwh) |
| 🕰️ | Old energy used, or sold (*Selling old energy*) | [Max. age of kWh](rules/discharging.md#-max-age-of-kwh) |
| 🛒 | Forced discharge – selling to the grid in the most expensive hours | |

## Status

| Emoji | Meaning |
|---|---|
| ☠️ | Critical error – see [FAQ and troubleshooting](faq-troubleshooting.md#logs-and-debug-info) |
| ⚠️ | Charging without a rule |

## Info

| Emoji | Meaning |
|---|---|
| ⚖️ | Balance: charged minus discharged kWh (charging history) |
| 🌅 / 🌇 | Sunrise / sunset |
| 💰 | Savings and revenue from discharging |
| 🔌 | What the discharged energy would have cost from the grid without the battery; the part that was sold counts at the sell price (charging history, in the 📈 price column; the price per kWh is in the brackets) |
| 💎 | What one kWh in the battery is worth to the plan now, after discharging loss and wear (battery level costs in the overview) |
| 🧾 | What the house's use (without the ignored consumers) would have cost without solar panels and battery (charging history and the plan's totals) |
| ≈ | An estimate: the figure after it is worked out from the data there is, not measured (charging history: from the use and the buy price of the hours; plan: hours without an expected use at the average of the others) |
| ⌛ | Average (e.g. the battery's power over the last interval) |
| 📦 | A group of periods |
