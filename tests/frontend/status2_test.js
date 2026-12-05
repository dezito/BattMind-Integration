// Status card tiles: BattMind savings today / this week / this month and the next plan step; CJP next departure.
// Also a month change inside the week, and missing history.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
}
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
const tiles = (h) => [...h.matchAll(/<button class="tile[^"]*"[^>]*>[\s\S]*?<div class="n">([^<]*)<\/div><\/div>\s*<div class="v[^"]*">([^<]*)(?:<small>([^<]*)<\/small>)?<\/div>(?:<div class="n">([^<]*)<\/div>)?/g)].map((m) => `${m[1]}: ${m[2]}${m[3] ? ` ${m[3]}` : ''}${m[4] ? ` (${m[4]})` : ''}`);
const wait = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  const st = E.demoStates('solar');
  const hass = { states: st, locale: { language: 'da' }, themes: { darkMode: true }, callWS: async (m) => E.demoHistory(m) };
  const H0 = 36e5, now0 = Date.now();
  let bmHtml = '';
  if (PREFIX !== 'cjp') {
  const bm = new defined[tag('status-card')](); bm.setConfig({ entities: ['soc', 'battery_power', 'home_power', 'solar_power', 'grid_power', 'kwh_charged_by_solar', 'price_now', 'analysis', 'battery_level_needed', 'last_full_charge'].map((k) => `sensor.battmind_demo_${k}`) });
  bm.hass = hass; await wait();
  console.log('BattMind tiles:'); tiles(bm.shadowRoot.innerHTML).forEach((t) => console.log('  ', t));
  bmHtml = bm.shadowRoot.innerHTML;
  // the expected values from the demo curve (history is read at the hour points; the curve is the same)
  const H = 36e5, now = Date.now(), d0 = new Date(); d0.setHours(0, 0, 0, 0); const w0 = new Date(d0); w0.setDate(w0.getDate() - ((w0.getDay() + 6) % 7));
  const m0 = new Date(d0.getFullYear(), d0.getMonth(), 1).getTime(), cur = Number(st['sensor.battmind_demo_analysis'].state);
  const f = (t) => { const r = E.demoHistory({ start_time: new Date(t - 15 * 6e4).toISOString(), end_time: new Date(t).toISOString(), entity_ids: ['sensor.battmind_demo_analysis'] })['sensor.battmind_demo_analysis']; return Number(r[r.length - 1].s); };
  const today = d0.getTime() === m0 ? cur : cur - f(d0.getTime());
  const week = w0.getTime() >= m0 ? cur - (w0.getTime() === m0 ? 0 : f(w0.getTime())) : f(m0 - 1) - f(w0.getTime()) + cur;
  console.log(`   expected today ≈ ${today.toFixed(2)} | week ≈ ${week.toFixed(2)} | month ${cur} (week ${w0.getTime() < m0 ? 'crosses a month change' : 'within the month'})`);
  // missing history: dashes, not guesses
  const bm2 = new defined[tag('status-card')](); bm2.setConfig({ entities: ['soc', 'analysis', 'price_now'].map((k) => `sensor.battmind_demo_${k}`) });
  bm2.hass = Object.assign({}, hass, { callWS: async () => { throw new Error('no recorder'); } }); await wait();
  console.log('no history:', tiles(bm2.shadowRoot.innerHTML).join(' | '));
  // insights: false keeps the card's own entities
  const bm3 = new defined[tag('status-card')](); bm3.setConfig({ insights: false, entities: ['soc', 'kwh_charged_by_solar', 'analysis'].map((k) => `sensor.battmind_demo_${k}`) }); bm3.hass = hass; await wait();
  console.log('insights false:', tiles(bm3.shadowRoot.innerHTML).join(' | '));
  }
  // a car
  st['sensor.cjp_demo_last_full_charge'] = { entity_id: 'sensor.cjp_demo_last_full_charge', state: new Date(now0 - 5 * H0).toISOString(), attributes: { device_class: 'timestamp', friendly_name: 'Sidst fuldt opladet' } };
  st['sensor.cjp_demo_analysis'] = { entity_id: 'sensor.cjp_demo_analysis', state: '93.3', attributes: { unit_of_measurement: '%', friendly_name: 'Klar til afgang' } };
  st['sensor.car_soc'] = { entity_id: 'sensor.car_soc', state: '41', attributes: { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'Batteriniveau' } };
  const cj = new defined[tag('status-card')](); cj.setConfig({ entities: ['sensor.car_soc', 'sensor.cjp_demo_charger_action', 'sensor.cjp_demo_current_charging_rule'] }); cj.hass = hass; await wait();
  console.log('CJP tiles:'); tiles(cj.shadowRoot.innerHTML).forEach((t) => console.log('  ', t));
  console.log('NaN/undefined:', /NaN|undefined/.test(bmHtml + cj.shadowRoot.innerHTML));
})();
