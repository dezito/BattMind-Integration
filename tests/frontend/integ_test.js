// Finding the integration entry from a card's entities: the usual entity ids (CJP also without a prefix), any entity id
// through the entity registry, and another integration's rule sensor never counts.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const E = helperOf(ctx);
if (!E.findIntegration) { console.log('skipped: findIntegration is not exported (mockup)'); process.exit(0); }
const S = (id) => ({ entity_id: id, state: 'x', attributes: {} });
const run = (states, entities, ids) => { const r = E.findIntegration({ states, entities }, ids, {}); return r ? r.base : null; };
const cases = PREFIX === 'cjp'
  ? [
    ['a car without a prefix', { 'sensor.cjp_current_charging_rule': S('sensor.cjp_current_charging_rule'), 'sensor.cjp_charger_action': S('sensor.cjp_charger_action') }, {}, ['sensor.cjp_charger_action'], 'cjp'],
    ['a car with a prefix', { 'sensor.cjp_tesla_current_charging_rule': S('x'), 'sensor.cjp_current_charging_rule': S('y') }, {}, ['sensor.cjp_tesla_analysis'], 'cjp_tesla'],
    ['entity ids the user chose (registry)', { 'sensor.bil_current_charging_rule': S('x') }, { 'sensor.bil_current_charging_rule': { platform: 'cable_juice_planner' } }, ['sensor.bil_analysis'], 'bil'],
    ['another integration\'s rule sensor', { 'sensor.battmind_current_charging_rule': S('x') }, { 'sensor.battmind_current_charging_rule': { platform: 'battmind' } }, ['sensor.battmind_analysis'], null],
  ]
  : [
    ['the usual entity ids', { 'sensor.battmind_current_charging_rule': S('x') }, {}, ['sensor.battmind_analysis'], 'battmind'],
    ['entity ids the user chose (registry)', { 'sensor.hjem_current_charging_rule': S('x') }, { 'sensor.hjem_current_charging_rule': { platform: 'battmind' } }, ['sensor.hjem_analysis'], 'hjem'],
    ['another integration\'s rule sensor', { 'sensor.cjp_tesla_current_charging_rule': S('x') }, { 'sensor.cjp_tesla_current_charging_rule': { platform: 'cable_juice_planner' } }, ['sensor.cjp_tesla_analysis'], null],
  ];
let bad = 0;
for (const [name, states, entities, ids, want] of cases) {
  const got = run(states, entities, ids);
  if (got !== want) bad++;
  console.log(`${name.padEnd(40)} ${got === want ? 'ok  ' : 'FAIL'} base=${got} (expected ${want})`);
}
console.log(bad ? `FAILED: ${bad}` : `ALL ${cases.length} CASES OK (${PREFIX})`);
