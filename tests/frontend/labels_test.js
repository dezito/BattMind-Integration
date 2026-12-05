// The texts the batch 2 features print, on the demo cards and with a few data variants.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, error: (...a) => console.log('ERR', ...a), warn() {} }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
const texts = (h, cls) => [...h.matchAll(new RegExp(`class="${cls}"[\\s\\S]*?<text[^>]*>([^<]*)<`, 'g'))].map((m) => m[1]);
(async () => {
  const dv = E.demoView();
  const cards = dv.sections.flatMap((s) => s.cards).filter((c) => c.type === `custom:${PREFIX}-demo-card`);
  for (const c of cards.filter((x) => /varmekort|tendens|fremskrivning|vifte|du er her|sidste år/.test((x.card.header || {}).title || ''))) {
    const el = new defined[tag('chart-card')](); el.setConfig(c.card);
    el.hass = { states: E.demoStates('solar'), locale: { language: 'da' }, themes: { darkMode: true }, callWS: async (m) => E.demoHistory(m) }; await el._regen();
    const h = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
    const cells = (h.match(/class="hm"/g) || []).length, rows = (h.match(/text-anchor="end">\d dag/g) || []).length;
    console.log(`${c.card.header.title.padEnd(48)} trend: ${texts(h, 'trend').join(' | ') || '-'} | proj: ${texts(h, 'proj').join(' | ') || '-'} | heat cells ${cells}, row labels ${rows} | you: ${texts(h, 'you').join('') || '-'} | NaN: ${/NaN|undefined/.test(h)}`);
  }
  // projection with a flat or too short series: no year
  const base = cards.find((x) => /fremskrivning/.test((x.card.header || {}).title || '')).card;
  for (const [name, gen] of [['flat', '/* capacity */ const d = new Date(); return Array.from({ length: 22 }, (_, i) => [new Date(d.getFullYear(), d.getMonth() - 22 + i, 15).getTime(), 75 + Math.sin(i * 1.9) * 0.6]);'],
    ['3 months', '/* capacity */ const d = new Date(); return Array.from({ length: 3 }, (_, i) => [new Date(d.getFullYear(), d.getMonth() - 3 + i, 15).getTime(), 75 - i]);']]) {
    const el = new defined[tag('chart-card')](); el.setConfig(Object.assign({}, base, { series: [Object.assign({}, base.series[0], { data_generator: gen })] }));
    el.hass = { states: E.demoStates('solar'), locale: { language: 'da' }, themes: { darkMode: true } }; await el._regen();
    console.log(`projection ${name}: ${texts(el.shadowRoot.innerHTML, 'proj').join(' | ')}`);
  }
})();
