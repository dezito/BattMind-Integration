// The charge power by battery level chart with the live bands (points only): a line between the points; and the
// price forecast chart (many series) on the analysis page: peaks on one series only.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, error: console.log, warn() {} }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
const bands = [[20, 10.94], [40, 10.87], [50, 11], [60, 10.95], [70, 11.05], [80, 11.36], [90, 11.07]].map(([s, kw]) => ({ phases: 3, soc_start: s, soc_end: s + 10, sessions: 0, sample_sessions: 1, observed_kw: kw, cap_kw: null }));
const H = 36e5, now = Date.now();
const pf = Array.from({ length: 72 }, (_, i) => ({ time: new Date(now - 24 * H + i * H).toISOString(), price: 2 + Math.sin(i / 5), forecast: 2.1 + Math.sin(i / 5.3), error: Math.sin(i / 6) * 0.3 }));
const pad = (n) => String(n).padStart(2, '0'), loc = (t) => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}`; };
const hours = Array.from({ length: 72 }, (_, i) => { const t = now - 48 * H + i * H, o = { t: loc(t), real: 2 + Math.sin(i / 5) }; for (let k = 1; k <= 7; k++) o['d' + k] = 2 + Math.sin(i / 5 + k * 0.1); o.corrected = 2.05 + Math.sin(i / 5); return o; });
const days = Array.from({ length: 20 }, (_, i) => { const o = { date: loc(now - (20 - i) * 864e5).slice(0, 10) }; for (let k = 1; k <= 7; k++) o['d' + k] = Math.sin(i / 3 + k) * 0.3; return o; });
const states = new Proxy({}, { get: (o, k) => (typeof k === 'string' && k.includes('.') ? { entity_id: k, state: 'learning', attributes: { bands, price_chart: [], price_forecast: { hours, days }, drives: [3, 7, 7, 12, 15, 18].map((temp, i) => ({ temp, km_per_kwh: 5 + (i % 3) })), segments: [2, 4, 4, 7, 11].map((kw, i) => ({ phases: 3, kw, loss: 0.08 + (i % 2) * 0.03 })) } } : undefined), has: () => true });
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true } };
(async () => {
  for (const n of [29, 24, 27, 25, 26]) {
    const cfg = Object.assign({}, cards[n].card, { analysis: true });
    const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
    const h = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
    const series = (el._data || []).map((d) => `${d.s.name}:${d.pts.filter((p) => p[1] !== null).length}`).join(' ');
    console.log(`#${n} ${cfg.header.title} | points per series: ${series}`);
    console.log(`   line between points: ${(h.match(/opacity="\.6"\/>/g) || []).length} | dots: ${(h.match(/<circle [^>]*r="4\.0"/g) || []).length} | peak dots: ${(h.match(/class="pk"/g) || []).length} | zero fill: ${/class="zf"/.test(h)}`);
  }
})();
