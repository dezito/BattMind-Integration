// Checks span.trim_to: when the data of that axis starts after the span's start (prices without the past hours of today),
// the chart starts at its first point; a series on another axis (the solar forecast from midnight) does not hold it open,
// and without trim_to, or with data from the start, the window is the span.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } }
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn() {}, error() {}, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const H = 36e5, d0 = new Date(); d0.setHours(0, 0, 0, 0);
const from = (t0) => `return Array.from({ length: 30 }, (_, i) => [${t0} + i * ${H}, 1 + (i % 5)]);`;
const run = async (trim, priceStart) => {
  const cfg = {
    type: `custom:${tag('chart-card')}`, graph_span: '48h', span: Object.assign({ start: 'day' }, trim === undefined ? {} : { trim_to: trim }),
    yaxis: [{ id: 'price' }, { id: 'solar', opposite: true }],
    series: [
      { entity: 'sensor.x', yaxis_id: 'price', type: 'column', data_generator: from(priceStart) },
      { entity: 'sensor.x', yaxis_id: 'solar', type: 'area', data_generator: from(d0.getTime()) },
    ],
  };
  const hass = { states: { 'sensor.x': { state: '1', attributes: {} } }, user: {}, locale: { language: 'en' }, themes: { darkMode: false } };
  const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
  return el._win[0];
};
(async () => {
  const late = d0.getTime() + 15 * H;
  const cases = [
    ['trim_to price, prices from 15:00', await run('price', late), late],
    ['trim_to true, the solar series from midnight', await run(true, late), d0.getTime()],
    ['no trim_to', await run(undefined, late), d0.getTime()],
    ['trim_to price, prices from midnight', await run('price', d0.getTime()), d0.getTime()],
  ];
  let bad = 0;
  for (const [name, got, want] of cases) { if (got !== want) bad++; console.log(`${name}: starts ${new Date(got).toISOString()} (expected ${new Date(want).toISOString()})`); }
  console.log(bad ? `FAIL: ${bad} windows` : 'trim_to OK');
})();
