// Lists which series every chart treats as an on/off state, and how a 1 / 0 value is shown.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } }
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn() {}, error() {}, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
let total = 0;
cards.forEach((item, n) => {
  if (!Array.isArray(item.card.series)) return;
  const el = new defined[tag('chart-card')](); el.setConfig(item.card); el._h = { locale: { language: 'da' } };
  el._cfg.series.forEach((s) => {
    if (!s._bool) return;
    total++;
    console.log(`#${n} ${item.src} ${s.name}: 1 → "${el._val(s, 1)}", 0 → "${el._val(s, 0)}", unit was ${JSON.stringify(s.unit)}`);
  });
});
console.log(`on/off series: ${total}`);
