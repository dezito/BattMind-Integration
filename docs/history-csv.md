# History as CSV

BattMind can save its history as files that a spreadsheet opens, and it can add hours from such a file to the charging history:
from an earlier BattMind export, or from another system you kept your battery's history in.

- [Export the history](#export-the-history)
- [Import a history](#import-a-history)
- [How the file must look](#how-the-file-must-look)
- [Convert a file from another system](#convert-a-file-from-another-system)
- [Error messages](#error-messages)
- [Undo an import](#undo-an-import)

## Export the history

Press **Export history as CSV**: at the bottom of the dashboard's **Settings** view (under *Problem or error?*) or on the
BattMind device. The action `battmind.export_history` does the same. Only administrators can use them and download the files.

A notification shows a link to each file. The links work for 24 hours, also without a login, for everyone who can see the notification.
When an automation runs the action there is no link: the notification only names the files. They are always in the config folder too:

```text
battmind_history/<name>_history_hours_<date>_<time>.csv
battmind_history/<name>_history_days_<date>_<time>.csv
```

The 5 newest exports are kept. The files hold no names, addresses or entity names, but they show when you use energy: look
through them before you share them.

| File | Rows |
|---|---|
| `hours` | The charging history: every hour the battery charged or discharged. Like on the dashboard, only the newest 72 of them are hours; the older ones are added up to one row per day (*Period* says which). This file can be [imported](#import-a-history) |
| `days` | The daily economy of the [analysis](dashboard-analysis.md): one row per day, up to yesterday. A day that was not recorded has empty cells. This file can't be imported |

### The format

- The column names are in your BattMind language, with the unit in parentheses. The currency is the one of your price sensors. When their unit
  does not say it, no currency is written. There is no row with totals.
- In English the columns are separated by a comma and the decimal sign is a point. In every other language it is a semicolon and a
  decimal comma, as spreadsheets in those languages expect. There is no thousands separator.
- Times are your local time as `YYYY-MM-DD HH:MM`, with the UTC offset in a column beside it (`UTC+01:00`), see
  [the hour that comes twice](#the-hour-that-comes-twice).
- **An empty cell is something BattMind does not know. It is never written as 0**, and a 0 is a real 0.
- A column with *estimated* in its name is an estimate.
- kWh, money and prices have 3 decimals, as BattMind stores them. The dashboard rounds each month's total, so a sum of the file can
  differ from it by the last decimal.
- The file is UTF-8 with Windows line ends. A text that a spreadsheet would take for a formula has a `'` in front.

Some columns of the `hours` file are worked out when you export and are not read back by an import: the shares of the battery (with the
battery size you have now), *Cost without solar and battery, estimated* (the house's use at the hour's buy price, for the rows where
the exact cost was not stored) and *Rules*, the names of the rules in your language. The *Rule keys* beside them are read back.

### The days

| Column | Unit | What it is |
|---|---|---|
| Date | | The day |
| Hours recorded | | How many of the day's hours the figures are from |
| House consumption | kWh | The house's meter |
| Ignored consumers | kWh | What you left out of the house's consumption |
| Solar production | kWh | |
| Charged, Discharged | kWh | The battery |
| Solar to the house, Battery to the house, Grid to the house | kWh | Where the house's energy came from |
| Solar to the battery, Grid to the battery | kWh | Where the battery's energy came from |
| Solar sold, Battery sold | kWh | What went to the grid |
| Battery level at the start, Battery level at the end | % | |
| Average buy price | money/kWh | The mean of the hours |
| Hours in the costs | | How many hours have a price: the next five columns are for them |
| Cost without solar and battery, Cost with solar only, Actual cost | money | The three bills of the analysis |
| Saved by solar, Saved by the battery | money | The differences between them |
| Plain self-use, estimated cost; Actual cost with wear; Saved against plain self-use, estimated | money | The [comparison with plain self-use](dashboard-analysis.md#savings-against-plain-self-use). Empty on a day that could not be compared |

### Open it in a spreadsheet

Double click the file. If everything ends up in one column, or the numbers are read as text or dates, your spreadsheet expects another
separator or decimal sign (for example BattMind in English and Excel in Danish). Then import the file instead of opening it:

- **Excel**: *Data* → *From Text/CSV*, choose *65001: Unicode (UTF-8)* and the delimiter.
- **LibreOffice Calc**: choose the character set *UTF-8*, the language and the separator in the dialog.
- **Google Sheets**: *File* → *Import*. The decimal sign follows *File* → *Settings* → *Locale*.

**Example: the savings per month.** Open the `hours` file. The start is in column A and the savings in column N. Write the first day of a
month in a free cell, for example `2026-10-01` in Z2, and beside it:

```text
=SUMIFS(N:N, A:A, ">="&Z2, A:A, "<"&EDATE(Z2,1))
```

Use `;` between the arguments where your spreadsheet does. A pivot table with the start grouped by month does the same for every column.

## Import a history

The import **only adds**. It never changes or replaces an hour BattMind already has, and it does not change the plan, the price of the
energy in the battery, the loss measurement or what BattMind has learned. The imported hours are shown in the history table on the
dashboard, are part of its totals per month, and are in later exports. They are **not** in the views of the analysis.

1. Make the file (see [how it must look](#how-the-file-must-look)) and give it a simple name that ends with `.csv`, for example
   `my_history.csv`.
2. Put it in the folder `battmind_history` in Home Assistant's config folder (`/config/battmind_history/`), for example with the *File
   editor* or *Samba share* app. Make the folder if it is not there.
3. Go to **Settings → Devices & services → BattMind → Configure → Import history from CSV** and choose the file.
4. BattMind checks the whole file and shows how many rows can be added, which are skipped and why, what is not known, and every error with its
   line. It also shows the period of the rows and what they add up to. Nothing has been written yet.
5. **Look at the sums.** 1000 times too many kWh means that the file is in Wh, and amounts that are 100 times too big that they are in øre, cents or
   pence. BattMind can't always tell that from a single row.
6. Submit to import. A backup is saved first. If the file was changed after the check, it is checked again and the new result is shown.

The action `battmind.import_history` does the same. It only checks the file until you set `dry_run: false`:

```yaml
action: battmind.import_history
data:
  config_entry_id: YOUR_ENTRY
  file: my_history.csv
  dry_run: false
```

The response of the check has a `file_hash`. Add it as `file_hash: ...` to the import, and the import stops if the file was changed after the check.

### The rules

- **All or nothing**: with one wrong row, nothing is imported.
- **A backup is made first.** If it can't be saved, nothing is imported.
- **It is stored or undone.** If the imported history can't be saved, the import is undone and an error says so.
- **A reload of BattMind waits for an import** for up to 30 seconds. An import that is not being saved by then is stopped, and nothing of it is kept.
- **A day that already has a history is left alone.** If BattMind has recorded or imported any hour of a day, every row of that day is skipped.
  So importing the same file twice adds nothing. Import a day with all its hours in one file.
- Today is skipped, because it has not ended. A time in the future is an error.
- Rows that are too old are skipped, and imported hours are removed when they get too old, like BattMind's own. That is when there are more calendar months
  between their month and the present one than the setting in **Configure → Planning and data storage** plus one: more than 13 with the default of 12.
  In October 2026, September 2025 is still kept and August 2025 is not.
- **A row for a day and rows for hours of the same day are added up.** That is right when the row for the day is only the rest of it, as in BattMind's own
  export. If it is the whole day, its energy is counted twice. The check says how many such days the file has: remove the row for the day or the hours.
- An hour where the battery neither charged nor discharged is skipped: the history does not hold such hours.
- As with BattMind's own hours, only the newest are kept as hours. Older ones are added up to one row per day.

## How the file must look

A text file with one row of column names and then one row per hour. Only three columns are required, so the smallest file looks like this:

```csv
start,charged_kwh,discharged_kwh
2026-09-14 02:00,2.4,0
2026-09-14 03:00,2.5,0
2026-09-14 18:00,0,1.9
```

A full one looks like this. The names are the English ones, and it uses semicolons and a decimal comma, but any of the
[formats below](#numbers-and-separators) will do:

```csv
Start;UTC offset;Period;Charged (kWh);Charged from the grid (kWh);Charged from solar (kWh);Charging cost;Charging price;Discharged (kWh);Cost of the discharged energy;Price of the discharged energy;Savings;House consumption (kWh);House consumption without ignored consumers (kWh);Solar production (kWh);Cost without solar and battery;Buy price;Sell price;Rule keys
2026-09-12 00:00;;day;6,2;4,1;2,1;3,9;;5,1;3,4;;4,3;14,2;14,2;9,8;24,1;1,7;0,9;
2026-09-15 02:00;UTC+02:00;hour;2,4;2,4;0;1,92;0,8;0;0;;0;0,4;0,4;0;0,32;0,8;0,3;cheapest_hour_fill_planner
2026-09-15 12:00;UTC+02:00;hour;1,5;0;1,5;0,45;0,3;0;0;;0;0,6;0,6;2,3;0,66;1,1;0,3;solar
2026-09-15 18:00;UTC+02:00;hour;0;0;0;0;;1,9;1,45;;3,3;1,9;1,9;0;4,75;2,5;1,6;discharging
```

### The columns

Use the English name, the name in your own language as BattMind's export writes it, or the key, which works in every language. The order does not
matter. A column BattMind does not know is not read, and the check names it. All kWh are for that hour (or that day).

| Name | Key | Required | Unit | Allowed values | Example | When it is empty |
|---|---|---|---|---|---|---|
| Start | `start` | **yes** | local time | a whole hour that has passed | `2026-09-14 02:00` | Error |
| UTC offset | `utc_offset` | no | | `UTC+01:00` or `+01:00`, the offset at your home at that time | `UTC+02:00` | Fine, except for [the hour that comes twice](#the-hour-that-comes-twice) |
| Period | `period` | no | | `hour`, or `day` when the row is a day (or the rest of a day whose other hours have their own rows) | `hour` | Read as `hour` |
| Charged | `charged_kwh` | **yes** | kWh | 0 or more, no more than the battery can do | `2.4` | Error: write 0 when it was 0 |
| Charged from the grid | `charged_grid_kwh` | no | kWh | 0 to *Charged* | `2.4` | *Charged* less *Charged from solar*. Unknown when both are empty |
| Charged from solar | `charged_solar_kwh` | no | kWh | 0 to *Charged* | `0` | *Charged* less *Charged from the grid*. Unknown when both are empty: no solar share is shown |
| Charging cost | `charge_cost` | no | money | what the hour's charging cost | `1.92` | Worked out from *Charging price*. Unknown when both are empty: shown as – and not in the totals of money |
| Charging price | `charge_price` | no | money/kWh | | `0.8` | Worked out from *Charging cost* |
| Discharged | `discharged_kwh` | **yes** | kWh | 0 or more, no more than the battery can do | `1.9` | Error: write 0 when it was 0 |
| Cost of the discharged energy | `discharge_cost` | no | money | what the energy in the battery had cost | `1.45` | Worked out from the price. Unknown when both are empty: shown as – and not in the totals of money |
| Price of the discharged energy | `discharge_price` | no | money/kWh | | `0.763` | Worked out from the cost |
| Savings | `savings` | no | money | can be negative | `3.3` | Unknown: shown as – and not in the totals of money |
| House consumption | `home_kwh` | no | kWh | 0 or more (a little below 0 is read, as a meter can show it) | `1.9` | Unknown |
| House consumption without ignored consumers | `use_kwh` | no | kWh | 0 or more | `1.9` | *House consumption* is used |
| Solar production | `solar_kwh` | no | kWh | 0 or more (a little below 0 is read) | `2.3` | Unknown |
| Cost without solar and battery | `cost_without` | no | money | the house's consumption, all of it bought (its sum is in the check) | `4.75` | Estimated from the consumption and the buy price (shown with ≈). Unknown without them: shown as – |
| Buy price | `buy_price` | no | money/kWh | can be negative | `2.5` | Unknown |
| Sell price | `sell_price` | no | money/kWh | can be negative | `1.6` | Unknown |
| Rule keys | `rule_keys` | no | | the keys BattMind's export writes, with `+` between them | `discharging` | No rule is shown. Leave it empty for a history from another system |

An amount and a price per kWh for the same energy must match, apart from rounding. *Charged from the grid* and *Charged from solar* must add up to
*Charged*.

When some hours of a day have no cost, the whole day's cost is unknown once the day is added up, so that a part of the cost never looks like all of it.

In the totals and the months of the history table, **–** means that no amount is known, and **+ ?** behind a sum that some rows have no amount, so
that the real sum is another one. The average price in parentheses is only of the kWh with an amount. There is no balance in money when a charging cost or
a cost of the discharged energy is missing.

### Dates and times

- Write the start of the hour as `2026-09-14 02:00`. `2026-09-14T02:00` and `2026-09-14 02:00:00` are read too.
- `14.09.2026 02:00` is read with the day first. `14-09-2026 02:00`, as some spreadsheets save it, is only read when a date in the file shows that
  the day is first (a day above 12). Otherwise it is an error, because `05-09-2026` could also be the 9th of May.
- Dates with `/` are not read.
- The time is your **local time**, the time zone Home Assistant is set to. It is not converted from UTC or another time zone.

### The hour that comes twice

When summer time ends, the hour from 02:00 to 03:00 comes twice. Then the *UTC offset* must say which one a row is, for example `UTC+02:00` for the
first and `UTC+01:00` for the second in Denmark. Without it the row is an error, because BattMind does not guess. The two rows are shown as one hour.

BattMind's own history holds that hour only once and can't tell the two apart. Its export writes both offsets in that row, `UTC+02:00/+01:00`, and
the import reads it back like that.

### Numbers and separators

- The columns are separated by a comma or a semicolon.
- Separated by commas: use a decimal point (`2.4`). Separated by semicolons: use a decimal comma (`2,4`) or a point.
- No thousands separator, no unit in the cell and no `1,5E+03`. A number that can be read in two ways is an error, for example `1.234` in a file with
  semicolons: is it one or one thousand?
- Energy is in **kWh, not Wh**. Money is in the currency of your price sensors, never in øre, cents or pence. It is not converted. When your price sensors
  only say `kr`, any krone is accepted in a column name.
- If a column name has a unit in parentheses it must be the right one, for example `Charged (kWh)`.
- Save the file as **CSV UTF-8**. It may have up to 20000 rows and 5 MB.

## Convert a file from another system

1. Open the file in a spreadsheet.
2. Rename the columns to the names above and delete what you don't need. Only the start, the charged kWh and the discharged kWh are required.
3. **One column for the battery**, with charging and discharging as plus and minus? Make two columns. With the power in C, where charging is positive:
   `=MAX(C2,0)` for charged and `=MAX(-C2,0)` for discharged.
4. **Wh instead of kWh?** Divide by 1000: `=D2/1000`.
5. **Quarters or minutes instead of hours?** Add them up per hour, for example with a pivot table that groups the time by day and hour. Add up kWh and
   money, but not prices per kWh: leave the prices out and give the cost instead.
6. **A meter that only counts up?** An hour's kWh is the reading at the end of the hour less the reading at the start.
7. **Times in UTC?** Change them to local time.
8. Leave a cell empty when you don't know the value. Write 0 only when it was 0.
9. Copy the calculated cells and paste them as values, and save the file as *CSV UTF-8*.

## Error messages

The check names the line and the column. The first 10 errors are shown.

| The message says | What to do |
|---|---|
| Columns are missing | The first row must have the names (or keys) of the start, the charged kWh and the discharged kWh. Check the spelling |
| There are more or fewer values than in the header | Often a decimal comma in a file separated by commas. Save it with semicolons, or use a decimal point |
| … is not a number | Remove the unit, spaces and thousands separators |
| … can be read in two ways | Use the decimal sign the message shows |
| … kWh is too much | The value is probably in Wh. Divide by 1000 |
| … is not a whole hour | Add up the quarters or minutes to hours |
| … can be read with the day or the month first | Write the date as `2026-09-14 02:00` |
| The hour is already on line … | Two rows are for the same hour. Add them up to one |
| This hour comes twice | Write the UTC offset, see [the hour that comes twice](#the-hour-that-comes-twice) |
| … does not fit that time at your home | The times are probably in UTC or another time zone. Change them to local time |
| … does not exist | The hour is skipped when summer time begins. The times are probably not in local time |
| The amount, the price per kWh and the kWh do not match | Check the unit of the price, or remove one of the two |
| From the grid and from solar do not add up | They must add up to the charged kWh. Remove one of them, and BattMind works it out |
| The unit is … | The kWh or the currency of the column is another one. Convert the values and correct the name |
| A value is longer than a CSV file can have | A quotation mark is probably missing on that line or before it. Or the file is not a CSV file, but for example a spreadsheet with a new name |
| … was changed after it was checked | Check it again and look at the result |
| The imported history could not be saved | Nothing was changed. See the log of Home Assistant: often the disk is full |
| BattMind is being reloaded | Wait a moment and try again. Nothing was imported |
| The file is not saved as UTF-8 | Choose *CSV UTF-8* when you save it |

## Undo an import

The backup from just before the import is in `battmind_backups` and has a name that ends with `_before_import.json`. Go to **Configure → Backup** and
import it. This puts **all** of BattMind's data and settings back to that time, so do it soon after the import: what was recorded since then is
replaced.
