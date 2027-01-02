# Ask an AI assistant about the battery

BattMind can give an AI conversation agent in Home Assistant two sets of tools. The first set only reads. The second set can
change two things, the battery hold and the extra consumption. Each change first returns a preview; the assistant is told to wait
for your yes before it confirms, but Home Assistant cannot prove that you said yes. Then you can ask Assist things like:

- *When should I start the dishwasher?* (a 2 hour run)
- *Why isn't the battery charging?*
- *What is the battery doing in the next few hours?*
- *How much has the battery saved this month?*

The read-only tools look the answer up in what BattMind has already calculated. They never change anything. The changing tools
are a separate API, described in [Changing the battery](#changing-the-battery-separate-api).

## Setup

1. Have an AI conversation agent in Home Assistant that can use Home Assistant's APIs (for example one of the built-in
   LLM integrations).
2. In that agent's settings, under the Home Assistant APIs or the tools it may use, tick **BattMind** (the read-only tools).
3. To let the agent make the changes below, also tick **BattMind (may make changes)**. It is a separate API: ticking one does
   not give the other.
4. Ask a question in Assist. Nothing happens unless you tick BattMind: the integration itself sends nothing.

BattMind registers both APIs as the first step when a battery entry is set up. The registrations stay while the entry is
unloaded, reloaded or fails to set up. If the entry is set up and not loaded, the tools answer `not_loaded`. Each
registration is removed only when the last battery entry is removed. The main fuse and the flexible load do not count.

With several batteries, the answer covers all of them; say the name of one (the name of its entry, e.g. *BattMind (garage)*)
to get only that one.

Before you remove or disable the BattMind integration, untick BattMind and BattMind (may make changes) in the AI agent's settings. Otherwise the agent
keeps pointing at tools that are no longer there.

## What the tools return

| Tool | What it answers | Source |
|---|---|---|
| `battmind_status` | The action now with `reason_code` (why it is that action) and its rules as codes, `automation_test` (true when the action is the test of an automation; it has no rules then), whether the battery is held and until when, the next grid charge period, the battery level as it was read at the last calculation (or `not_measured`), the `level_target` the user has set with the level expected per day and what it costs extra (null while it is off, and an unknown cost is null), the buy and sell price now, `sell_forecast_marked`, the currency and the times of the plan | the published action, the plan and its calculation |
| `battmind_plan` | Up to 48 hourly rows from the current hour: `buy_average` (the buy price weighted by length), `buy_min`, `buy_max`, `sell`, whether the buy price is a forecast, `actions` (what the plan does in the hour, each action with its own start and end, for example grid charging or a sale; a charge covers only its own price period, and the rest of the hour gets the action the plan lists for it, or the default `force_solar_only_charging` when the battery-level flow covers that hour; an hour the plan does not cover has no action), and `expected_level_percent` at the end of the hour | the plan's price chart and planned periods |
| `battmind_cheapest_start` | For a run of `run_hours` (up to 24), the cheapest unbroken start, optionally before `latest_finish` or within `within_hours` (up to 168), its finish, its cost per kW of power, and the cost of starting now. With `energy_kwh` (0.1 to 50, only when the user has said it) also `real_cost`: what the run really costs with the solar surplus and the battery, and whether to start now or wait | the plan's buy prices; for `real_cost` the plan itself |
| `battmind_savings` | The savings after wear for each published month, this month, and the total for the period the answer names. Each month says whether its figures cover only part of the month (`saved_partial`); the total lists those months (`partial_months`) and `period.months` says how many months it covers | the saved analysis |

Times are local times with their UTC offset. The status and plan answers give three times: `plan_calculated` (when the plan
was calculated), `last_checked` (the last time a calculation got all the way through and renewed the action) and `read_at`
(when the battery level was read). Rules and reasons are codes: `reason_code` (why the action is what it is) takes one of `planned_charging`, `force_discharge`, `export_reserve`, `battery_level_unknown`, `planned_discharge`, `max_hours_old_discharge`, `blocked_solar`, `temperature_stop`, `temperature_unknown`, `not_planned`, `not_supported`, `automation_test`; `rules` lists the active rules as codes with the short texts of BattMind's translations.

### Reason codes

A tool that cannot answer says so with `available: false` and one of these reasons:

- `not_loaded`: the battery entry is not loaded (it was reloaded, failed to set up, or is not set up).
- `not_calculated_yet`: BattMind has not published a plan since it started.
- `calculation_failed`: the last calculation did not get through. The answer gives no figures for the action, and says only
  that; the error text is in BattMind's log, not in the answer.
- `plan_stale`: the last plan is older than its valid time, so the action and the plan are not shown.
- `no_prices`, `prices_not_known_far_enough`, `window_too_short`, `no_unbroken_priced_run`: the known prices do not cover
  the question.
- `no_price_period`: no price period covers the current time.
- `second_pass_of_repeated_hour`: the time now is the second pass of a repeated hour in autumn. The live prices have no
  price for that pass, so the price now and the cost of starting now are not given.
- `not_measured`: the battery level is not measured now (for example the sensor is unavailable). It is never shown as 100 %.
- `no_months_published`: no month of savings has been published yet.
- `unknown_name`, `invalid_run_hours`, `invalid_energy_kwh`, `invalid_within_hours`, `invalid_latest_finish`,
  `give_within_hours_or_latest_finish_not_both`: the question was not understood; the answer names the valid values.
- `error`: the tool failed; the details are only in BattMind's log.

The expected battery level of an hour (`expected_level_percent`) is the level the plan expects at its end: BattMind's
battery level flow for every planned hour. It is given only when the level is measured; otherwise `expected_level_reason` says
`not_measured`, or `not_predicted` when the plan has no level for that hour.

A tool never fills a gap with a guess or with 0.

## How the cheapest start works

- It uses the **buy price** of the plan only. It does not count solar production, the battery's losses or its wear, so it
  is a guide to the price, not to the cost of the energy from your battery.
- With `energy_kwh` the answer also has `real_cost`, which counts them: the same calculation and the same reasons as
  [start an appliance now or wait](actions.md#start-an-appliance-now-or-wait). The other figures stay as they are.
- The search is exact in real time: it looks at every start in the known prices and reports the cheapest one. Ties go to
  the earlier start.
- A run is one unbroken block. A period without a price is never part of it, and a run is never planned across such a gap.
  Each unbroken stretch of prices is searched.
- Each price row lasts one slot of its grid: the smallest spacing of the rows (quarter hours or hours). A row is never
  stretched over a gap. The exception is an hour filled from the price history, which lasts the hour.
- A run may span several price periods: its cost is the buy price integrated over the run, in real time.
- In a repeated autumn hour (the clock goes back) the live price chart has the first pass only. The last period before the
  second pass lasts its own length, so the second pass is never priced: a run does not use it, and starting in it gives
  `second_pass_of_repeated_hour`.
- Forecast prices are marked as forecasts, and the answer says when the run uses one.
- `started_now` gives the cost of a run that starts now, with the same buy prices, and `saving_for_1_kw_vs_now` is the
  difference. It is never negative.

## Savings

- The savings are after wear, as on the analysis page.
- `saved_battery`, `saved_solar` and `saved_total` are marked with `saved_estimated` when BattMind estimated them.
- `saved_partial` is true for a month whose figures cover only part of it: an hour without a real price or not recorded, or a day
  recorded before the figures existed. `partial_months` in the total names those months.
- `estimated_saved_vs_self_use` is what BattMind saved compared with plain self-use, the inverter's own control. It is always an
  estimate and can be negative ([how it is calculated](dashboard-analysis.md#savings-against-plain-self-use)). `vs_self_use_days` is
  the number of days in it and `vs_self_use_days_left_out` the days that could not be compared. `null` means unknown, not 0.
  `total_estimated_saved_vs_self_use`, `total_vs_self_use_days` and `total_vs_self_use_days_left_out` are the same for the period.
- The total covers the period the answer names: at most the last 13 months that BattMind publishes. No published months
  means `no_months_published`, not 0.

## Plan and currency

- The plan rows are hourly, with at most 48 from the current hour. `hours_truncated` says when more rows exist, and
  `known_until` says how far the known prices go.
- The sell price is never marked as a forecast: BattMind's price chart marks only the buy price as a forecast.
- The currency comes from the price sensors' configuration. If no price sensor names a currency, the answer gives `null`
  rather than guessing one.

## Changing the battery (separate API)

The second API is **BattMind (may make changes)**. It has four tools:

| Tool | What it does |
|---|---|
| `battmind_hold_battery` | Holds the battery from discharging for `minutes`, from 5 to 180. |
| `battmind_release_battery_hold` | Releases the hold set by an AI assistant. Holds from other sources stay. |
| `battmind_set_extra_consumption` | Sets extra consumption: `kw` from 0 to 20, or `percent` from 0 to 300 (not both), from `start` until `end`. `start` defaults to now, `end` to the next midnight; a period is at most 7 days. |
| `battmind_clear_extra_consumption` | Clears the extra consumption. |

Every change goes the same way:

1. The first call has no `confirmation`. It returns a **preview**: what changes, from what to what, until when, what else it
   does and how to undo it. Nothing is changed.
2. The assistant is told to read the preview to you and to call again with the `confirmation` code only after your clear yes. The code is
   valid for 5 minutes, works once, and only for the same values, battery, assistant, platform and user as the preview.
3. BattMind writes the values, reads them back and says `changed: true` only if the read back matches. It says
   `device_confirmed: false`: it confirms its own state, not what the inverter did.

Home Assistant cannot prove that a person said yes. The code proves that the assistant asked for this exact change after a
preview; whether you agreed is what the assistant tells BattMind. Read the preview yourself before you say yes.

### What a hold does

A hold changes the action the battery is published with: while the plan would discharge the battery, it publishes solar-only
charging instead. It does not change a planned sale, blocked solar charging, grid charging or the temperature stops.

- Every AI assistant shares one source, so a hold set by an AI assistant is one hold: asking again replaces its end time. The battery is held while any source holds it, and releasing the assistant's hold does not release another source's hold.
- Asking again for a hold from the same source replaces its end time; a hold from another source keeps running.
- The preview names the other sources that hold the battery and says what stays held after the change.
- A hold is refused while the automation test holds the battery or while the calculation keeps failing, and when the battery cannot run the action (`not_supported`).
- A hold ends at its time, on a reload or restart of Home Assistant (the holds are kept in memory), or when the calculation has failed twice in a row, and then no hold is taken.
- A release shows at once, except while an automation test runs: then the sensor shows the test's action until the test ends.

### Reading an answer

- `hold_reason` is the reason the setter gave for the hold. For example, `changed: true` with `planned_sale` means the hold was
  set, but the plan is selling the battery, and a hold does not stop a planned sale.
- `start_moved_to` appears when an extra-consumption start had already passed when you said yes: it is moved to the time of the
  yes, the end must still be later, and the answer names the new start.
- After a change to the extra consumption the plan is calculated again within a few seconds, so a plan question right after may
  still show the old one. A hold does not calculate the plan again.

### Who may change it

- The change is checked against the Home Assistant permission **control** on the entities it uses, for the user of the
  conversation: a hold uses the `powerwall_action` sensor (there is no hold entity: the hold is what that sensor publishes);
  extra consumption uses the kW and percent numbers and the start and end times; clearing uses the reset button.
  Administrators have that permission; a user without it gets `no_permission`. This is checked at the preview and again
  when you say yes.
- A conversation without a user is not checked against a user; the code is still bound to the assistant and the platform.
- At most 10 applied changes per hour per battery. Refusals do not count.
- With several batteries, say the name of the one you mean. Two batteries with the same name are refused as `ambiguous_name`;
  BattMind never picks the first.

### Undo and the change log

Each preview says how to undo: a release, a new hold for the minutes that are left, clearing, or setting the old values again.
Every applied change is kept in memory (the last 50; the status tool shows the last 10 as `recent_changes`, with the time,
what changed, and the old and new values). The log is not saved: a reload or a restart of Home Assistant empties it, and the
codes of pending previews are dropped by a reload.

### Refusals

A refusal changes nothing. The `reason` is one of:

| Reason | Meaning |
|---|---|
| `not_loaded` | The battery entry is not loaded, or it is being unloaded. |
| `unknown_name` / `ambiguous_name` | No battery, or several with the name you gave; `valid_names` lists them. |
| `invalid_minutes` | A hold is not 5 to 180 minutes. |
| `invalid_amount` / `both_amounts` / `amount_above_limit` | An amount is missing or not a number above 0, both `kw` and `percent` were given, or it is above 20 kW or 300 %. |
| `invalid_time` | A time that is not a date and time, or an impossible date (30 February), or a local time that does not exist on the clock change. Give a time with an offset. |
| `ambiguous_local_time` | A local time in the repeated hour of the clock change. An offset does not help: the settings store a local time, so choose a time outside that hour. |
| `past_time` / `end_not_after_start` / `period_too_long` | The end has passed (a start a few minutes old is taken as now, one older than 10 minutes is refused), the end is not after the start, or the period is longer than 7 days. At the yes, a start that has passed is moved on to now, and a period whose end has passed is refused. |
| `already_held` / `nothing_to_change` | The hold is already on, or there is nothing to release or clear. |
| `automation_test_running` / `calculation_failing` | A hold is refused while the automation test holds the battery or the calculation keeps failing. |
| `no_permission` / `user_unknown` | The user may not control the entities, or the user is not known to Home Assistant. |
| `entity_missing` | An entity the change needs is not in the entity registry. |
| `rate_limited` | 10 applied changes in the last hour. |
| `code_unknown` / `code_expired` / `code_wrong_tool` / `code_wrong_actor` / `code_altered` | The code was used, is too old, belongs to another tool, assistant or platform, or the values are not the ones previewed. A code is single use. |
| `not_supported` | The battery cannot run the action a hold would publish. |
| `reloaded` (status) | The battery entry was reloaded during the write: the change may have been made, `changed` is null. |
| `state_changed` | The battery's state changed since the preview. The answer is a new preview with a new code. |
| `failed` (status, `write_failed`) | The write was made but the read back does not show it: `changed` is false. A failed extra consumption write is rolled back where it still holds what this change wrote. |
| `not_known` (status) | The request was cancelled while the change ran, or the answer could not be made. Nothing is assumed (`changed` is null): ask for the status, its `recent_changes` shows what is set. |
| `error` | The tool failed while answering: the status is `not_known`, not a claim that nothing changed. |

If the write itself fails, `changed` is `false` and the answer says what was rolled back. Extra consumption is written as one
change: a failure restores the fields that still hold what this change wrote.

## Privacy

The integration itself sends nothing anywhere: the tools only answer when your assistant asks them. What the assistant
does with the answers depends on it. With a **cloud AI**, the answers, including the battery level, the prices, the plan and
the savings, go to that provider. With a **local AI** they stay in your home. Ticking BattMind under an assistant is what
allows this. The change log (`recent_changes`: the time, what changed, the old and new values) is part of the status answer
of the read-only tools, so it goes to the same place as the other answers. It is kept only in memory.

## Limits

- The read-only tools read what BattMind has published. They cannot start a calculation, and a plan that is stale is not used.
- The changing tools change only the battery hold and the extra consumption. They never change prices, the settings of the plan or the battery itself.
- The cheapest start looks at buy prices only, apart from `real_cost` (see above), and at the prices BattMind knows; it cannot
  see prices further ahead than the plan.
- The savings are the ones BattMind shows on its analysis page; their basis is described under
  [Analysis](dashboard-analysis.md#analysis).
