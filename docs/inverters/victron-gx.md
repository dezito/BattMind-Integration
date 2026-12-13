# Victron (GX with ESS)

<!-- {% raw %} -->

Actions for the [blueprint](../actions.md#the-blueprint) with Home Assistant's
[Victron GX](https://www.home-assistant.io/integrations/victron_gx/) integration, and a MultiPlus or Quattro
(VE.Bus) with ESS on a GX device (Cerbo GX, Ekrano GX or another Venus OS device). Change `10000` to the value
from your main fuse (see [Charge from grid](#charge-from-grid)), `5000` to your system's value (watt), and `10` to
your normal minimum SoC.

> **Not tested on a real inverter.** The entities below are checked against the integration's source code
> (Home Assistant 2026.11 and 2026.12) and Victron's ESS documentation, but nobody has run these actions on a
> Victron yet. Steps marked **derived** are not described by Victron. Try each action once by hand
> (*Developer tools → Actions*, or *Run actions* on the automation) and watch the battery before you rely on
> them. If they work for you, please share them under
> [Blueprint setups](https://github.com/dezito/BattMind-Integration/discussions/categories/blueprint-setups).

A Multi RS and other inverters with their own ESS settings are not covered by this page.

## Before you start

- Set the ESS mode to **Optimized (without BatteryLife)** (on the GX under *Settings → ESS → Mode*, or with
  the integration's *ESS mode* select). With BatteryLife, the GX raises the minimum SoC by itself, so the
  actions below don't do what they say.
- Turn off Dynamic ESS (the *DESS mode* select to `off`). It plans charging and selling by itself and would
  work against BattMind.
- Set the **AC input current limit** on the GX to what your main fuse allows. *Charge from grid* asks for a lot
  of power from the grid, and this limit keeps the Multi's own current below the fuse on its phase, also when Home
  Assistant does not run. It does not see loads on the grid side of the Multi (e.g. a car charger before AC-in).
- For *Forced discharge*, the GX must be allowed to send power to the grid: *ESS max feed-in power* must be
  `-1` (no limit) or at least the export below.
- Keep `10000` and `-5000` within the min. and max. that the entities show on the GX device's page. The GX
  device reports them, and Home Assistant refuses a value outside them, which ends the action with an error.
- The entity ids below are examples. The prefix is the GX device's name (`cerbo_gx` here, or e.g.
  `victron_venus`), and Home Assistant's language can change it. Copy the real ids from the GX device's page.
- Newer Home Assistant versions name the entities *Grid setpoint* (was *AC power setpoint*), *ESS maximum
  inverter power* (was *ESS max inverter power limit*) and *DVCC maximum charge current* (was *ESS max charge
  current*). An entity keeps the id it got when it was created.
- Choose *Edit in YAML* in each action field and paste.

## How it works

The actions use three ESS settings on the GX device:

| Entity | Normal value | What it does |
|---|---|---|
| *AC power setpoint* (`number.cerbo_gx_ac_power_setpoint`) | `50` W (Victron's default) | the grid power ESS aims for. Positive: take power from the grid. Negative: send power to the grid |
| *ESS min SoC limit* (`number.cerbo_gx_ess_min_soc_limit`) | your normal minimum, here `10` % | when the battery is down to this level, the house is supplied from the grid |
| *ESS max inverter power limit* (`number.cerbo_gx_ess_max_inverter_power_limit`) | `-1` (no limit) | the maximum power the Multi converts from DC to AC |

Every action writes all three, so nothing from an earlier action is left behind. Some things follow from this:

- The setpoint is a target for the grid, not a charge or discharge power. With a positive setpoint, the
  battery gets what the house doesn't use; if the house uses more than the setpoint, the battery discharges to
  keep it. With a negative setpoint, solar power is sent to the grid first, and the battery gives the rest. In
  a sunny hour, *Forced discharge* therefore takes less from the battery.
- Victron describes a recharge state: when the battery has fallen more than 5 % below the minimum SoC, it is
  charged from the grid back up to it. That is why *Solar charging only* sets the minimum to the battery's
  current level and never above it, and uses your normal minimum when the battery level is unavailable.
- The GX device stores these settings. Victron warns that writing a setpoint again and again wears the GX
  device's flash memory. Each step below therefore writes only when the value is different, so the repeat
  every 5 minutes writes nothing when nothing has changed.

The battery level is `sensor.cerbo_gx_dc_battery_charge` (*DC battery charge*).

## Charge from grid

`10000` is the grid power to aim for, in total over the phases: the house and a car that charges are part of it,
and the battery gets what is left. Base it on the main fuse:

> setpoint = (main fuse − 1 A margin − the house's usual peak on a phase) × 230 V × phases

e.g. (25 − 1 − 10) × 230 × 3 = 9660 W, so `9600` on a three-phase system. A car charging at 11 kW is then more than the
setpoint, and the battery discharges into it to keep the grid at the setpoint, as described above. The setpoint is a
total: one phase with more load than the others can still go above its fuse, and the AC input current limit is what
protects the Multi's phase. The Multi charges as fast as the battery, the charger and DVCC allow, up to the AC input
current limit.

Don't put BattMind's [Grid charge limit](../main-fuse.md) (`grid_charge_power`) here: that is the battery's own power,
while the setpoint already includes the house and the car.

```yaml
- if:
    - "{{ states('number.cerbo_gx_ac_power_setpoint') | float(0) != 10000 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ac_power_setpoint
      data:
        value: 10000
- if:
    - "{{ states('number.cerbo_gx_ess_min_soc_limit') | float(0) != 10 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_min_soc_limit
      data:
        value: 10
- if:
    - "{{ states('number.cerbo_gx_ess_max_inverter_power_limit') | float(0) != -1 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_inverter_power_limit
      data:
        value: -1
```

## Forced discharge

`-5000` sends 5000 W to the grid. Use your battery's max. discharge power.

```yaml
- if:
    - "{{ states('number.cerbo_gx_ac_power_setpoint') | float(0) != -5000 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ac_power_setpoint
      data:
        value: -5000
- if:
    - "{{ states('number.cerbo_gx_ess_min_soc_limit') | float(0) != 10 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_min_soc_limit
      data:
        value: 10
- if:
    - "{{ states('number.cerbo_gx_ess_max_inverter_power_limit') | float(0) != -1 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_inverter_power_limit
      data:
        value: -1
```

## Discharge allowed (normal operation)

```yaml
- if:
    - "{{ states('number.cerbo_gx_ac_power_setpoint') | float(0) != 50 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ac_power_setpoint
      data:
        value: 50
- if:
    - "{{ states('number.cerbo_gx_ess_min_soc_limit') | float(0) != 10 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_min_soc_limit
      data:
        value: 10
- if:
    - "{{ states('number.cerbo_gx_ess_max_inverter_power_limit') | float(0) != -1 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_inverter_power_limit
      data:
        value: -1
```

## Solar charging only

Charge from solar, never discharge. The minimum SoC follows the battery level in whole percent, so the house is
supplied from the grid and solar power still charges the battery. The repeat interval moves the minimum along
with the battery level. When you try it, check that *ESS min SoC limit* shows the level that was written:
older versions of the integration show the setting in steps of 5 %, and it is not verified that the GX device
takes every whole percent.

```yaml
- variables:
    victron_min_soc: >-
      {{ [states('sensor.cerbo_gx_dc_battery_charge') | int(0), 10] | max }}
- if:
    - "{{ states('number.cerbo_gx_ac_power_setpoint') | float(0) != 50 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ac_power_setpoint
      data:
        value: 50
- if:
    - "{{ states('number.cerbo_gx_ess_min_soc_limit') | int(0) != victron_min_soc | int }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_min_soc_limit
      data:
        value: "{{ victron_min_soc }}"
- if:
    - "{{ states('number.cerbo_gx_ess_max_inverter_power_limit') | float(0) != -1 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_inverter_power_limit
      data:
        value: -1
```

## While the car is charging

Use the same steps as *Solar charging only*: the battery doesn't discharge into the car.

## Stop battery

BattMind always uses this action, so fill it in. Use the steps of *Solar charging only*: they stop the
discharge, but not charging. When the battery level is unavailable, the minimum falls back to your normal
minimum, and the battery can still discharge down to it. A battery with its own BMS connected to the GX (DVCC)
already stops charging when its temperature is unsafe, and BattMind's stop is only a secondary safeguard.

To also stop charging, you can add the step below (**derived**: Victron describes the limit as no limit with
`-1` and as a maximum in ampere with a positive number, but not what `0` does). It limits the solar chargers and
the Multi together.

```yaml
- if:
    - "{{ states('number.cerbo_gx_ess_max_charge_current') | float(0) != 0 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_charge_current
      data:
        value: 0
```

If you add it, put this step in **every other action**, so the limit is lifted again (`-1`, or the limit you
normally use):

```yaml
- if:
    - "{{ states('number.cerbo_gx_ess_max_charge_current') | float(0) != -1 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.cerbo_gx_ess_max_charge_current
      data:
        value: -1
```

## Solar charging blocked

Victron's ESS settings have no mode that stops solar charging but still lets the battery discharge. Leave this
field empty and select the action under *Modes the battery can't run* in the BattMind setup (see
[Actions](../actions.md#when-the-inverter-cant-run-an-action)).

## Repeat interval

Keep **Repeat interval** at the default 5 minutes. It moves the minimum SoC along with the battery level in
*Solar charging only*, and puts the settings right if they are changed elsewhere, e.g. on the GX device or in
VRM.

<!-- {% endraw %} -->
