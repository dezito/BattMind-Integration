// Cable Juice Planner's plan boxes: a spread day without work or trip (distance_forecast spread: true, from its midnight) is
// not a trip to leave for, and the cheapest hours name the unit of a price sensor on the card: a currency before /kWh only
// (never a distance such as km/kWh, never a sub-unit such as øre or ct, never the Home Assistant currency).
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
  get clientWidth() { return 420; }
}
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const E = helperOf(ctx);
if (PREFIX !== 'cjp') { console.log('skipped: the Cable Juice Planner cards only'); process.exit(0); }

const H = 3600000;
const now = Date.now();
const iso = (t) => new Date(t).toISOString();
const midnight = new Date(); midnight.setHours(0, 0, 0, 0);
const tomorrow = midnight.getTime() + 864e5; // a spread day starts at its midnight, so it is in the future
const RULE = 'sensor.cjp_demo_current_charging_rule', BATTERY = 'sensor.cjp_demo_car_battery';
const price = [];
for (let t = Math.floor(now / H) * H; t < now + 40 * H; t += H) price.push({ time: iso(t), buy: 1 + 0.5 * Math.sin(t / 3.6e6), sell: 0.5 });
const hass = (attrs, extra) => {
  const states = {
    [BATTERY]: { entity_id: BATTERY, state: '50', attributes: { unit_of_measurement: '%', device_class: 'battery' } },
    [RULE]: { entity_id: RULE, state: 'x', attributes: Object.assign({ price_chart: price, charge_plan: [], battery_forecast: [] }, attrs) },
  };
  return { states: Object.assign(states, extra || {}), locale: { language: 'en' }, themes: { darkMode: true }, config: { currency: 'EUR' }, callWS: async () => ({}) };
};
// the plan boxes of the status card for these entities
const insights = (h, entities) => {
  const el = new defined[tag('status-card')]();
  el.setConfig({ entities });
  el.hass = h;
  return el._insights(E.findIntegration(h, entities, {}));
};
let bad = 0, n = 0;
const check = (name, ok) => { n++; if (!ok) bad++; console.log(`${name.padEnd(66)} ${ok ? 'ok  ' : 'FAIL'}`); };
const sensor = (id, unit) => ({ [id]: { entity_id: id, state: '1', attributes: { unit_of_measurement: unit } } });
// the cheapest hours' text for the price sensors given ([entity id, unit] pairs, in the order of the card)
const cheapestWith = (units) => {
  const extra = Object.assign({}, ...units.map(([id, unit]) => sensor(id, unit)));
  const entities = [BATTERY, ...units.map(([id]) => id)];
  return insights(hass({}, extra), entities).find((x) => x.c === '#2ee6c8');
};

// 1. a spread day in front of the car's trip: the next trip is the car's trip
const trip = now + 3 * H;
const spreadOnly = hass({ distance_forecast: [{ time: iso(tomorrow), end: iso(tomorrow + 864e5), km: 40, spread: true }] });
const withTrip = hass({
  distance_forecast: [{ time: iso(tomorrow), end: iso(tomorrow + 864e5), km: 40, spread: true }, { time: iso(trip), end: iso(trip + H), km: 95 }],
  battery_forecast: [{ time: iso(now), battery_level: 60 }, { time: iso(trip - 9e5), battery_level: 50 }],
});
const nextTrip = (ins) => ins.find((x) => x.kind === 'trip');
check('a spread day is not the next trip: the car trip is', nextTrip(insights(withTrip, [BATTERY])).t === trip);
// 2. only spread driving planned: no next trip, the box says "–"
const none = nextTrip(insights(spreadOnly, [BATTERY]));
check('only spread driving planned: no next trip', none && none.t === null && none.v === '–');
// 3. the cheapest hours: a currency before /kWh on the card
const kr = cheapestWith([['sensor.cjp_demo_price_now', 'kr/kWh']]);
check('the cheapest hours show the price sensor unit (kr/kWh)', !!kr && kr.s.endsWith(' kr/kWh'));
// 4. no price sensor on the card: no unit, and never the Home Assistant currency (EUR here)
const noUnit = cheapestWith([]);
check('no price sensor on the card: no unit and no EUR', !!noUnit && /\d$/.test(noUnit.s) && !/EUR|€/.test(noUnit.s));
// 5. a distance unit first (km/kWh, CJP's own consumption sensor): skipped, the currency after it counts
const afterKm = cheapestWith([['sensor.cjp_demo_km_per_kwh', 'km/kWh'], ['sensor.cjp_demo_price_now', 'kr/kWh']]);
check('km/kWh first on the card, then kr/kWh: the unit is kr/kWh', !!afterKm && afterKm.s.endsWith(' kr/kWh'));
// 6. a distance unit alone: no unit
const kmOnly = cheapestWith([['sensor.cjp_demo_km_per_kwh', 'km/kWh']]);
check('km/kWh alone: no unit', !!kmOnly && /\d$/.test(kmOnly.s));
// 7. a sub-unit: øre/kWh is 100 times off the krone price, so no unit
const ore = cheapestWith([['sensor.cjp_demo_price_now', 'øre/kWh']]);
check('øre/kWh: no unit', !!ore && /\d$/.test(ore.s));
// 8. a sub-unit: ct/kWh, no unit
const ct = cheapestWith([['sensor.cjp_demo_price_now', 'ct/kWh']]);
check('ct/kWh: no unit', !!ct && /\d$/.test(ct.s));
console.log(bad ? `FAILED: ${bad} of ${n}` : `ALL ${n} CHECKS OK`);
