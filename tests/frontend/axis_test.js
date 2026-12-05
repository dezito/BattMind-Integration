// Checks the y-axis labels of the price chart: no negative tick when no price is negative.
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
const now = Date.now(), d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => { const d = new Date(t), p = (n) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:00`; };
const check = async (lo, hi, label) => {
  const price_chart = Array.from({ length: 672 }, (_, i) => ({ time: iso(d0.getTime() + i * 9e5), buy: lo + (hi - lo) * (0.5 + 0.5 * Math.sin(i / 12)), sell: lo * 0.5 + (hi - lo) * 0.3 * (0.5 + 0.5 * Math.sin(i / 12)), forecast: i > 250 }));
  const states = { 'sensor.battmind_powerwall_action': { state: 'x', attributes: { price_chart, charge_timestamps: [], force_discharge_timestamps: [] } }, 'sensor.price_chart_provider': { state: 'ok', attributes: {} } };
  ['today', 'tomorrow', 'day_3'].forEach((k, day) => { states[`sensor.solcast_pv_forecast_forecast_${k}`] = { state: '1', attributes: { detailedHourly: Array.from({ length: 24 }, (_, hr) => ({ period_start: iso(d0.getTime() + (day * 24 + hr) * 36e5), pv_estimate: Math.max(0, 4 * Math.sin(((hr - 6) / 12) * Math.PI)) })) } }; });
  const hass = { states, user: {}, locale: { language: 'da' }, themes: { darkMode: false } };
  const item = JSON.parse(fs.readFileSync(cardsFile, 'utf8'))[0];
  const cfg = helperOf(ctx).resolveTemplates(item.card, helperOf(ctx).evalVariables(item.wrapper.variables, hass), hass);
  const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
  const labels = [...el.shadowRoot.innerHTML.matchAll(/class="ax" text-anchor="end">([^<]+)</g)].map((m) => m[1]);
  const html = el.shadowRoot.innerHTML;
  const sun = (html.match(/class="pfx" style="fill:(#ffd36a|orange);/g) || []).length;
  console.log(`   sun sparks: ${sun} | sun outline: ${html.includes('stroke:#ffb020')} | sun fill top: ${html.includes('stop-color:#ffd23f')}`);
  const hot = (html.match(/class="pfx"/g) || []).length - sun, cold = (html.match(/class="pfx bub"/g) || []).length;
  console.log(`${label}: left axis labels = ${labels.join(' | ')} | sparks ${hot}, bubbles ${cold}, NaN: ${/NaN|undefined/.test(html.replace(/<style>[\s\S]*?<\/style>/, ''))}`);
  el._zoom = 864e5; el._draw();
  const h2 = el.shadowRoot.innerHTML;
  console.log(`   24 t zoom: sparks ${(h2.match(/class="pfx"/g) || []).length}, bubbles ${(h2.match(/class="pfx bub"/g) || []).length}`);
  if (label.startsWith('prices 0.8')) console.log('   sample:', (html.match(/<circle[^>]*class="pfx"[^>]*>/) || [''])[0]);
};
(async () => { await check(0.8, 7.2, 'prices 0.8–7.2'); await check(-0.6, 3, 'prices -0.6–3'); await check(1.5, 3.2, 'prices 1.5–3.2'); })();
