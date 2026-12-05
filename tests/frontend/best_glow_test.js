// Checks the best-month glow on money columns: it shows for any money unit (a symbol, kr, Ft, an ISO code), not for other
// units, and not with effects_off: [best] (cost charts, where the dearest month is no best month).
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } dispatchEvent() {} }
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn() {}, error() {}, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const glows = async (unit, extra) => {
  const cfg = Object.assign({
    type: `custom:${tag('chart-card')}`, graph_span: '150d', span: { end: 'day' },
    series: [{ entity: 'sensor.x', type: 'column', unit, data_generator: 'const d = 30 * 864e5, t = Date.now(); return [[t - 4 * d, 10], [t - 3 * d, 40], [t - 2 * d, 20], [t - d, 15]];' }],
  }, extra || {});
  const hass = { states: { 'sensor.x': { entity_id: 'sensor.x', state: '1', attributes: {} } }, user: {}, locale: { language: 'en' }, themes: { darkMode: false } };
  const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
  return el.shadowRoot.innerHTML.includes('class="twk"');
};
(async () => {
  const cases = [
    [' kr', await glows(' kr'), true],
    [' $', await glows(' $'), true],
    [' ₴', await glows(' ₴'), true],
    [' Ft', await glows(' Ft'), true],
    [' AUD', await glows(' AUD'), true],
    [' kWh', await glows(' kWh'), false],
    [' %', await glows(' %'), false],
    [' kr with effects_off: [best]', await glows(' kr', { effects_off: ['best'] }), false],
  ];
  let bad = 0;
  for (const [name, got, want] of cases) { if (got !== want) bad++; console.log(`${name}: glow ${got} (expected ${want})`); }
  console.log(bad ? `FAIL: ${bad} best-month glows` : 'best-month glow OK');
})();
