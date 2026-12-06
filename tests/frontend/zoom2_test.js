// Zoom tabs on the real price vs forecast chart: tabs shown, "All" first, a 1-day zoom centred on now, pan works,
// and no tabs on the same chart outside the analysis page or on other analysis charts.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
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
const H = 36e5, now = Date.now(), pad = (n) => String(n).padStart(2, '0');
const loc = (t) => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}`; };
const hours = Array.from({ length: 150 }, (_, i) => { const t = now - 72 * H + i * H, o = { t: loc(t), real: t <= now ? 2 + Math.sin(i / 5) : null }; for (let k = 1; k <= 7; k++) o['d' + k] = 2 + Math.sin(i / 5 + k * 0.1); o.corrected = 2; return o; });
const cache = {};
const states = new Proxy({ 'sensor.battmind_current_charging_rule': { state: 'x', attributes: {} } }, { get: (o, k) => (k in o ? o[k] : (typeof k === 'string' && k.includes('.') ? (cache[k] = cache[k] || { entity_id: k, state: '1', attributes: { price_forecast: { hours, days: [] } } }) : undefined)), has: () => true, ownKeys: (o) => Reflect.ownKeys(o) });
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true } };
const tabs = (h) => [...h.matchAll(/<button data-z="(\d+)" aria-pressed="(true|false)">([^<]*)</g)].map((m) => `${m[3]}${m[2] === 'true' ? '*' : ''}`).join(' ');
(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  for (const n of [10, 25, 11, 7]) {
    for (const ana of [true, false]) {
      const el = new defined[tag('chart-card')](); el.setConfig(Object.assign({}, cards[n].card, ana ? { analysis: true } : {})); el.hass = hass; await el._regen();
      console.log(`#${n} analysis=${ana}: tabs ${tabs(el.shadowRoot.innerHTML) || '-'}`);
      if (n === 10 && ana) {
        el._zoom = 864e5; el._pan = 0; el._draw();
        const foot = (el.shadowRoot.innerHTML.match(/<div class="foot"><span>([\s\S]*?)<\/span><span>/) || [])[1] || '';
        const [ws] = el._win, h = el.shadowRoot.innerHTML;
        console.log(`   1 dag: tabs ${tabs(h)} | window ${htmlText(foot).replace(/\s+/g, ' ').trim()} | fan ${/class="fan"/.test(h)} | NaN ${/NaN|undefined/.test(h.replace(/<style>[\s\S]*?<\/style>/, ''))}`);
        el._pan += 864e5 * 0.5; el._draw();
        console.log(`   after › : ${htmlText((el.shadowRoot.innerHTML.match(/<div class="foot"><span>([\s\S]*?)<\/span><span>/) || [])[1] || '').replace(/\s+/g, ' ').trim()}`);
      }
    }
  }
})();
