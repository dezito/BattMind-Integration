// Reproduces the tooltip of the "learned charge power by battery level" chart (CJP #29) with stub DOM elements.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
const el = (extra) => Object.assign({ innerHTML: '', style: {}, offsetWidth: 160, setAttribute() {}, listeners: {}, addEventListener(t, f) { this.listeners[t] = f; }, getBoundingClientRect: () => ({ left: 0, width: 600 }), querySelector: () => null }, extra);
class HTMLElement {
  attachShadow() {
    const nodes = { '.plot': el(), '.tip': el(), '#cur': el(), '#dots': el() };
    this.shadowRoot = { innerHTML: '', querySelector: (s) => nodes[s] || null, querySelectorAll: () => [], addEventListener() {}, nodes };
    return this.shadowRoot;
  }
  dispatchEvent() {}
}
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const cfg = JSON.parse(fs.readFileSync(cardsFile, 'utf8'))[29].card;
cfg.series.forEach((s, i) => { s.name = ['1 fase', '3 faser', '1 fase, målt', '3 faser, målt'][i]; });
// the live bands: only measured values, no learned cap yet
const withCap = process.argv[4] === 'cap';
const bands = [[20, 10.94], [40, 10.87], [50, 11.0], [60, 10.95], [70, 11.05], [80, 11.36], [90, 11.07]].map(([s, o]) => ({ phases: 3, soc_start: s, cap_kw: withCap ? o - 0.3 : null, observed_kw: o }));
console.log(withCap ? '== with learned values (line + measured points)' : '== live data (measured points only)');
const states = { 'sensor.cjp_soc_charging_power_model': { entity_id: 'sensor.cjp_soc_charging_power_model', state: 'learning', attributes: { bands } } };
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true } };
(async () => {
  const card = new defined[tag('chart-card')](); card._w = 632; card.setConfig(cfg); card.hass = hass; await card._regen();
  const n = card.shadowRoot.nodes;
  const svg = card.shadowRoot.innerHTML;
  console.log('paths:', [...svg.matchAll(/<path d="[^"]{0,30}[^>]*style="stroke:([^";]+)[^>]*>/g)].map((m) => m[1]).join(', ') || 'none', '| marker circles:', (svg.match(/<circle cx=/g) || []).length);
  // sweep the cursor over the plot and list each distinct tooltip
  let last = '';
  for (let x = 0; x <= 600; x += 3) {
    n['.tip'].innerHTML = ''; n['.plot'].listeners.pointermove({ clientX: x });
    const txt = htmlText(n['.tip'].innerHTML.replace(/<div class="r">/g, ' | ')).replace(/\s+/g, ' ').trim();
    if (txt && txt !== last) { console.log(`  x=${String(x).padStart(3)}: ${txt}`); last = txt; }
  }
})();
