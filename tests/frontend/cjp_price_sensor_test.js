// Cable Juice Planner's status card takes the unit of the cheapest hours from the price sensor the dashboard names
// (price_sensor, the buy sensor of the first provider), and from a currency price sensor on the card. The cost price
// (kwh_cost_price) and the Home Assistant currency are never used.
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
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
if (PREFIX !== 'cjp') { console.log('skipped: the Cable Juice Planner cards only'); process.exit(0); }

const H = 3600000;
const now = Date.now();
const iso = (t) => new Date(t).toISOString();
const RULE = 'sensor.cjp_current_charging_rule', BUY = 'sensor.price_buy', COST = 'sensor.cjp_kwh_cost_price';
const price = [];
for (let t = Math.floor(now / H) * H; t < now + 40 * H; t += H) price.push({ time: iso(t), buy: 1 + 0.5 * Math.sin(t / 3.6e6), sell: 0.5 });
const hass = (buyUnit) => ({
  states: {
    [RULE]: { entity_id: RULE, state: 'x', attributes: { price_chart: price, charge_plan: [], battery_forecast: [] } },
    [BUY]: { entity_id: BUY, state: '1.2', attributes: { unit_of_measurement: buyUnit } },
    [COST]: { entity_id: COST, state: '1.2', attributes: { unit_of_measurement: 'EUR/kWh' } },
  },
  locale: { language: 'en' }, themes: { darkMode: true }, config: { currency: 'EUR' }, callWS: async () => ({}),
});
// the cheapest-hours box of the status card for a config
const cheapestText = (buyUnit, cfg) => {
  const el = new defined[tag('status-card')]();
  el.setConfig(cfg);
  el.hass = hass(buyUnit);
  const integ = { base: 'cjp', rule: RULE, action: null, analysis: null, label: 'Cable Juice Planner', device: null };
  const box = el._insights(integ).find((x) => x.c === '#2ee6c8' && x.s !== undefined);
  return box ? box.s : '';
};

let failures = 0;
const check = (ok, what) => { if (!ok) { failures += 1; console.log(`FAIL ${what}`); } };

// 1. the price sensor the card names gives the unit
check(/ kr\/kWh$/.test(cheapestText('kr/kWh', { entities: [RULE], price_sensor: BUY })), 'the price sensor the card names gives the unit');
// 2. without price_sensor, a currency price sensor on the card still gives it
check(/ kr\/kWh$/.test(cheapestText('kr/kWh', { entities: [RULE, BUY] })), 'a currency price sensor on the card gives the unit');
// 3. a unit per kWh that is no currency (a distance) gives no unit
check(!/\/kWh/.test(cheapestText('km/kWh', { entities: [RULE], price_sensor: BUY })), 'a distance per kWh is no currency');
// 4. the cost price (Home Assistant currency) is never used, with or without a price sensor
check(!/EUR|\/kWh/.test(cheapestText('km/kWh', { entities: [RULE, COST] })), 'the cost price and the Home Assistant currency are never used');
// 5. a price_sensor that does not exist gives no unit
check(!/\/kWh/.test(cheapestText('kr/kWh', { entities: [RULE], price_sensor: 'sensor.missing' })), 'a missing price sensor gives no unit');

if (failures) { console.log(`${failures} PROBLEMS`); process.exit(1); }
console.log('cjp price sensor: ok');
