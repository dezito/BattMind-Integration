# Storm warning

Optional. BattMind can keep the battery charged for a storm: it reads a weather warning, the wind gusts of a weather
forecast, or both, and makes sure the battery is at a level that covers the house while the storm lasts.

It is off until you choose a warning entity or a weather entity. Then the dashboard gets a *Storm warning* section, and
`sensor.battmind_storm_warning` (the status) is made. With a warning entity `number.battmind_storm_cover_hours` is made
too. Clearing the options removes them again.

> **Without a backup power supply** the house is cut off from the grid in a power cut, and a full battery does not run
> it. The function only helps an installation where the battery can keep the house running in an outage. Use it only
> if it fits yours.

---

<a id="-set-it-up"></a>

## 🌪️ Set it up

**Configure → Solar panels, weather and storm warning → Storm warning**

- **Storm warning (MeteoAlarm):** the binary sensor of the built-in MeteoAlarm integration for your region. Empty
  = off.
- **Lowest level that counts:** 2 = yellow, 3 = orange (default), 4 = red.

Only MeteoAlarm's attribute format is read (`onset`, `expires`, `awareness_level` such as `3; orange; Severe`, and
`awareness_type` such as `1; wind`). A warning from another integration is not understood and is ignored with the
status *Level or type unreadable*.

- **Weather forecast with wind gusts:** a weather entity whose *hourly* forecast has wind gusts. Empty = off. See
  [Wind gusts in the forecast](#wind-gusts-in-the-forecast).
- **Wind gusts from** (the next page, only with a weather entity): the limit, in the unit of the weather entity. The
  page shows the strongest gust the forecast has right now, so you can see at once whether it has gusts at all.

You can use one of them or both. With both, either of them is enough.

---

## Which warnings count

| Rule | Why |
|---|---|
| Only wind (1), snow/ice (2) and thunderstorms (3) | A forest fire or a heat warning is no reason to charge. |
| Only at or above the chosen level | A yellow warning is common and does not call for a charged battery by default. |
| **Only with a start time** (`onset`) | MeteoAlarm shows a warning as *on* before it has started, and a warning without a start time could mean "now" or "sometime". Nothing is planned for it: the status says *No start time (ignored)*. |
| The end is the warning's `expires` | Without one, the warning covers **Hours a storm warning without an end time covers** (default 12) from its start. The number is 1 to 72. |
| A level or a type that cannot be read is ignored | It is never taken for a storm. |

A warning that has started is *Active*; one that starts later is *Coming*. A warning that starts after the days the
plan covers is *Starts after the plan*. A warning that has ended, or ends before it starts, is ignored.

---

<a id="wind-gusts-in-the-forecast"></a>

## Wind gusts in the forecast

MeteoAlarm does not cover every country, and a warning can come late. BattMind can also find the storm itself, in the
hourly forecast of a weather entity.

| Rule | Why |
|---|---|
| **Only wind gusts count**, never the plain wind speed | Gusts are what fells trees. They are often 1.5 times the plain wind speed or more, so the plain wind would miss a storm. |
| A storm is an hour with gusts at or above the limit | Default 25 m/s (90 km/h, 56 mph, 49 kn). You can choose 10 to 60 m/s. |
| The hours next to it with gusts from 90 % of the limit belong to it | The storm does not start and end exactly at the limit. |
| It starts at most 12 hours before its first hour at the limit and ends at most 12 hours after the last one | Days of strong wind just under the limit do not make the storm longer and keep the battery full. |
| A lull of up to 3 hours does not split a storm | There is hardly time to charge the battery again in it. |
| A storm that has been found stays until its gusts are below 90 % of the limit | A forecast that moves around the limit does not switch the plan, or the message, on and off. |
| A forecast with a row every 2 or 3 hours is read as it is | Each row covers the hours until the next one. |

**Together with a MeteoAlarm warning** either of them is enough. When they overlap, or have at most 3 hours between
them, they are one storm: from the first start to the last end. Otherwise each has its own hours and its own level. The
*Reason* on the dashboard, the line in the plan and the notification say which of them it is.

**When the forecast has no gusts** the status is *Forecast without wind gusts*, and BattMind does not say that there is
no storm. After an hour a repair says it too, or after 7 days when the weather entity has given gusts before (some
weather services leave them out in calm weather). Then choose another weather entity.

**When the forecast can't be read** the plan goes on as usual, and the last forecast counts for up to 24 hours: the
internet connection is often lost in the storm itself. After that the status is *Weather forecast unavailable*, and
nothing is kept for a storm nobody knows about any more. A storm that has been found is remembered over a restart.

The forecast is read every 30 minutes. When it failed it is read again after 5 minutes, then after 10 and 20, so a weather
service that does not answer is not asked all the time. The 24 hours count from when BattMind read the forecast: Home Assistant does
not say when the weather service made it. A new plan is only made when the hours of the storm change, not at every forecast or when
the gusts get stronger or weaker.

Not all weather integrations give gusts, and some only in the hourly forecast of some regions. The page with the limit
shows it: a dash (–) means that there are none.

---

## What the plan keeps

For the hours of the warning the plan keeps a battery level (the *Level kept* on the dashboard):

- **The need** is the house use the forecast expects in the hours of the warning, **with no solar**, plus a buffer,
  divided by the discharge efficiency (the energy that has to be in the battery for the house to get it).
  With *Count standby use in the plan* on, the battery system's
  [measured standby use](../dashboard-analysis.md#measured-standby-use) of those hours is part of it.
- **The buffer** is how far the consumption forecast was off over the last 30 days, but at least **20 %** and at most
  100 %. Until there are enough days with a recorded forecast, it is 20 %. The status shows which one is used.
- **The level falls hour by hour:** at the end of an hour the battery has to hold the minimum level plus what is
  still needed after that hour. The hour before the warning starts holds all of it. It is never more than the
  maximum level.
- **Nothing is sold under the level**, and the plan holds the battery rather than let the house use the energy
  that is kept.
- **Charging is placed in the cheapest hours** before the level is needed, so a storm costs what the cheapest way
  there costs. Energy older than *Max. age of kWh* may be kept for the storm: the storm level goes first.
- **If the level cannot be reached in time** (too little charge power, or the warning is close), the battery is
  charged as high as possible and the plan does not fail. *short_percent* on the sensor says how far short it is.

The same level is kept whether the [whole period optimisation](optimizer.md) controls the battery or the rules do:
the charge is marked 🌪️ and is not one of the rules with a switch, so no switch can turn it off. With
[use midnight battery level](selling.md#use-midnight-battery-level) every day is planned on its own, and a day ends
high enough for a storm that starts just after midnight to be reachable.

The kept level steers the plan only: the costs and totals in the overview are real money, without it.

Good to know:

- A charge that is needed for the storm is marked 🌪️ as a whole, also the part that goes beyond the need, so it is not
  stopped by a switched-off charging rule.
- The window is counted in clock time: a warning without an end time that crosses a daylight-saving change is an hour
  shorter or longer in real time.
- A warning that starts inside the hour that is going on has no hour before it: the level is kept from the end of that hour.
- While *Use midnight battery level* is on, only the next day's level is carried over: a day ends high enough for
  the next day to reach its level with full charge power, not more.

---

## The status and the dashboard

`sensor.battmind_storm_warning` has one of these states: *No warning*, *Warning entity unavailable*, *Below the
chosen level*, *Not a storm warning*, *No start time (ignored)*, *Level or type unreadable (ignored)*, *Ended*, *End
before start (ignored)*, *Starts after the plan*, *Coming*, *Active*, *Forecast without wind gusts* or *Weather forecast
unavailable*.

Attributes: `awareness_level`, `awareness_type`, `start`, `end` (with the time zone), `end_from` (`entity`, `hours` or `gusts`),
`expected_use_kwh`, `buffer_percent`, `buffer_from` (`measured`, `measured_before_holiday` or `default`), `needed_percent`, `needed_capped` (the need is
more than the battery holds above its minimum), `need_complete`, `keep_from`, `keep_percent`, `plan` (`optimal` or `rules`:
what controls the battery) and `short_percent`.

With a weather entity chosen there are more: `sources` (`warning`, `gusts` or both), `cause` (the same in words),
`gust_unit`, `gust_limit`, `highest_gust` and `highest_gust_text` (the strongest gust ahead, with its time),
`forecast_read`, `gusts_missing` and `windows` (every storm with its start, end, sources, expected use and level).

`need_complete` is `false` when an hour of the warning has no consumption forecast: a new installation has no history to
forecast from, and a warning can reach past the days the plan covers. The need is then at least what is shown (a forecast of 0
is never taken as no need), so a level may be missing or too low until there is history. The state is `entity_unavailable`
(not `unavailable`, which is Home Assistant's own state) when the warning entity is missing or unavailable, and
`forecast_unavailable` when the weather forecast can't be read and there is no warning. With both chosen and both missing it
is the warning entity that is shown.

The [what-if simulator](../what-if-simulator.md) does not simulate the storm warning: it replays past days.
