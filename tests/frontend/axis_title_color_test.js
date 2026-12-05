// Checks the colour of a y-axis title: apex_config.title.style.color colours it (as in apexcharts), an axis without one
// keeps the theme colour, and a value that is no colour is ignored (it is written into the SVG).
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
const gen = (v) => `const t = Date.now(); return [[t - 72e5, ${v}], [t - 36e5, ${v + 5}], [t, ${v + 2}]];`;
(async () => {
  const cfg = {
    type: `custom:${tag('chart-card')}`, graph_span: '24h', span: { start: 'day' },
    yaxis: [
      { id: 'level', min: 0, max: 100, apex_config: { title: { text: '%', style: { color: '#4CAF50' } } } },
      { id: 'charge', opposite: true, apex_config: { title: { text: 'kWh' } } },
      { id: 'distance', opposite: true, apex_config: { title: { text: 'km', style: { color: 'red" onload="x' } } } },
    ],
    series: [
      { entity: 'sensor.x', yaxis_id: 'level', color: '#4CAF50', type: 'area', data_generator: gen(40) },
      { entity: 'sensor.x', yaxis_id: 'charge', color: '#2196F3', type: 'column', data_generator: gen(3) },
      { entity: 'sensor.x', yaxis_id: 'distance', color: '#FF9800', type: 'area', data_generator: gen(30) },
    ],
  };
  const hass = { states: { 'sensor.x': { state: '1', attributes: {} } }, user: {}, locale: { language: 'en' }, themes: { darkMode: false } };
  const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
  const html = el.shadowRoot.innerHTML;
  const title = (text) => (html.match(new RegExp(`<text[^>]*class="axt"[^>]*>${text}</text>`)) || [''])[0];
  const pct = title('%'), kwh = title('kWh'), km = title('km');
  const ok = pct.includes('style="fill:#4CAF50"') && kwh && !kwh.includes('style=') && km && !km.includes('style=') && !html.includes('onload');
  console.log(`% title: ${pct}\nkWh title: ${kwh}\nkm title: ${km}`);
  console.log(ok ? 'axis title colours OK' : 'FAIL: axis title colours');
})();
