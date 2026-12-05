// Feeds every apexcharts-card config of the dashboard templates through em-chart-card (stubbed DOM, synthetic states).
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const warns = [];
const con = { info() {}, log() {}, error: (...a) => warns.push(a.map(String).join(' ')), warn: (...a) => warns.push(a.map(String).join(' ')) };
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, window: {}, console: con, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];

const H = 3600000, now = Date.now(), d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => { const d = new Date(t), p = (n) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:00`; };
const price_chart = Array.from({ length: 672 }, (_, i) => ({ time: iso(d0.getTime() + i * 9e5), buy: 2 + Math.sin(i / 12), sell: 1 + Math.sin(i / 12) * 0.7, forecast: i > 250 }));
const months = Array.from({ length: 13 }, (_, i) => ({ month: `2026-${String((i % 12) + 1).padStart(2, '0')}`, label: 'Dec 25', savings: 50 + i, savings_home: 40, savings_sale: 10, wear: 5, charged: 100, charged_grid: 60, charged_solar: 40, discharged: 90, cycles: 9, home: 300, solar_share: 0.3, battery_share: 0.2, self_sufficiency: 0.5 }));
const states = new Proxy({
  'sensor.battmind_powerwall_action': { state: 'discharge_allowed', attributes: { price_chart, battery_level_flow: Array.from({ length: 40 }, (_, i) => ({ hour: iso(now + i * H), battery_level: 50 + 30 * Math.sin(i / 5) })), charge_timestamps: [iso(now + 5 * H).replace('T', ' ')], force_discharge_timestamps: [], force_solar_only_charging_timestamps: [] } },
  'sensor.battmind_analysis': { state: '64', attributes: { months, plans: [], forecast: {}, efficiency_curves: { charging: [{ power: 1000, efficiency: 95 }, { power: 5000, efficiency: 92 }], discharging: [], measured: {} } } },
  'sensor.price_chart_provider': { state: 'ok', attributes: {} },
}, { get: (o, k) => (k in o ? o[k] : (typeof k === 'string' && k.includes('.') ? { entity_id: k, state: '1', attributes: { price_chart, battery_forecast: [], charge_plan: [] } } : undefined)), has: () => true });
const hass = { states, user: { name: 'x' }, locale: { language: 'da' }, themes: { darkMode: true } };

(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  let fail = 0;
  for (const [n, item] of cards.entries()) {
    let cfg = item.card;
    try {
      if (item.wrapper) { const vars = helperOf(ctx).evalVariables(item.wrapper.variables, hass); cfg = helperOf(ctx).resolveTemplates(cfg, vars, hass); }
      const el = new defined[tag('chart-card')]();
      el.setConfig(cfg);
      el.hass = hass;
      await new Promise((r) => setTimeout(r, 5));
      await el._regen();
      const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
      const bad = /NaN|undefined|Infinity|\[object Object\]/.exec(html);
      const title = ((cfg.header || {}).title || '').slice(0, 40);
      const errs = (el._data || []).filter((d) => d.err).length;
      if (bad) { fail++; const i = html.indexOf(bad[0]); console.log(`FAIL #${n} ${item.src} "${title}" → ${bad[0]}: ...${html.slice(Math.max(0, i - 160), i + 60)}`); }
      else console.log(`ok   #${n} ${item.src.padEnd(26)} ${String(html.length).padStart(6)} ch  series=${cfg.series.length} genErr=${errs}  "${title}"`);
    } catch (e) { fail++; console.log(`THROW #${n} ${item.src}: ${e.stack.split('\n').slice(0, 3).join(' | ')}`); }
  }
  console.log(`warnings: ${warns.length}`); warns.slice(0, 8).forEach((w) => console.log('  ', w.slice(0, 200)));
  console.log(fail ? `FAILURES: ${fail}` : 'ALL OK');
})();
