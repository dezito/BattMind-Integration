# Roadmap

What may come to BattMind, and what has to be in place first. Nothing on this page is promised, and no date is set.
What BattMind does today is on the [Features](features.md) page.

## An electric car as a battery: vehicle-to-home and vehicle-to-grid

**Status: not started. Parked until bidirectional chargers, and the rules for them, are in place.**

| Term | What it is |
|---|---|
| **V2H** (vehicle-to-home) | the car gives power to the house, behind the meter: to save on expensive hours, to raise the own use of solar, or as a backup in a power cut |
| **V2G** (vehicle-to-grid) | the car sends power out on the grid, and is paid for it. In the countries where this is on sale, an aggregator usually decides when the car discharges |

Technically the two are the same discharge. The difference is whether the power stays behind the meter or leaves it,
and that decides the rules, taxes and settlement. A car that only powers a socket (V2L, vehicle-to-load) needs no
planning and is not planned.

### What BattMind could do

- **V2H: the car as a second, temporary battery.** The planner would plan a discharge of the car in the same way as it
  plans the home battery today, with the same buy and sell prices, wear and minimum profit. The car is not always
  there, so the planner needs something it does not need for the home battery:
  - an availability window (the car is home and plugged in),
  - a minimum charge level at departure, which is never discharged below,
  - a daily limit for the energy discharged, and a price for the wear of the car's battery per kWh,
  - the power limits of the charger and of the [main fuse](main-fuse.md), which the car shares with the rest of the house.
- **V2G: V2H plus a sell price for the energy that leaves the house.** It would use the same rules as the sale of
  the home battery's energy. Where an aggregator controls the discharge, BattMind would only give it the availability
  window and the minimum level, and read the result.
- **Safety stays with the charger.** BattMind would never decide to run the house on the car when the grid is gone:
  that is the charger's own protection.

### What has to be in place before it can be built

1. **A charger that can be tested against.** There is no standard discharge status in OCPP or ISO 15118-20, so a
   discharge is read from the sign of the power (negative is discharging) or from the charger's own entities. How to do
   that cannot be designed without a real bidirectional charger in Home Assistant.
2. **Rules in Denmark.** The grid company has to approve the charger, not the car. Taxes and the settlement of power
   sent out on the grid are not settled, and the same goes for the car's warranty and insurance when it is used this way.
3. **A decision on who controls the charger.** [Cable Juice Planner](https://github.com/dezito/Cable-Juice-Planner-Integration)
   controls the charging of the car today. If BattMind also discharges it, exactly one of them must own the charger,
   and Cable Juice Planner's charge and stop actions need a discharge action. Cable Juice Planner knows the departure
   time and the wanted charge level, which BattMind would need.
4. **A decision on the shape.** The car could be an entry of its own, like a [flexible load](flexible-load.md), or only
   a set of values that BattMind reads and shows without planning anything.

### What you can do today

BattMind has no car discharge, and the home battery plan does not change with a car. Cable Juice Planner plans the
charging of the car, and a [flexible load](flexible-load.md) can run a load in the cheapest hours of a window.

The market is moving: V2G is on sale in a few countries (the United Kingdom, Germany and France among them), and the
European rules for new charge points (ISO 15118-20) apply from 2027, but how far they reach is disputed. A bidirectional
charger on sale in Denmark, and the Danish rules for it, would be the signal to take this up.
