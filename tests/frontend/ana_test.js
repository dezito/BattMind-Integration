// Which template charts get which analysis effect (rendered with analysis: true), that none appear without the flag,
// that the markup is the same on a redraw, and that the strategy marks only the analysis views.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const src = fs.readFileSync(file, 'utf8');
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const con = { info() {}, log() {}, error: (...a) => console.log('ERR', ...a), warn() {} };
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: con, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${src}`, ctx, { filename: file });

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
const H = 3600000, now = Date.now(), d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => { const d = new Date(t), p = (n) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:00`; };
const price_chart = Array.from({ length: 672 }, (_, i) => ({ time: iso(d0.getTime() + i * 9e5), buy: 2 + Math.sin(i / 12), sell: 1 + Math.sin(i / 12) * 0.7, forecast: i > 250 }));
const months = Array.from({ length: 13 }, (_, i) => ({ month: `2026-${String((i % 12) + 1).padStart(2, '0')}`, label: 'Dec 25', savings: 50 + i, savings_home: 40, savings_sale: 10, wear: 5, charged: 100, charged_grid: 60, charged_solar: 40, discharged: 90, cycles: 9, home: 300, solar_share: 0.3, battery_share: 0.2, self_sufficiency: 0.5 }));
const states = new Proxy({
  'sensor.battmind_powerwall_action': { state: 'discharge_allowed', attributes: { price_chart, battery_level_flow: Array.from({ length: 40 }, (_, i) => ({ hour: iso(now + i * H), battery_level: 50 + 30 * Math.sin(i / 5) })), charge_timestamps: [iso(now + 5 * H).replace('T', ' ')], force_discharge_timestamps: [], force_solar_only_charging_timestamps: [] } },
  'sensor.battmind_analysis': { state: '64', attributes: { months, plans: [], forecast: {}, efficiency_curves: { charging: [{ power: 1000, efficiency: 95 }, { power: 5000, efficiency: 92 }], discharging: [], measured: {} } } },
}, { get: (o, k) => (k in o ? o[k] : (typeof k === 'string' && k.includes('.') ? { entity_id: k, state: '1', attributes: { price_chart, battery_forecast: [], charge_plan: [] } } : undefined)), has: () => true });
const hass = { states, user: { name: 'x' }, locale: { language: 'da' }, themes: { darkMode: true } };
const marker = { peaks: /class="pk"/, avgline: /class="avg"/, nowcol: /class="nowcol"/, zerofill: /class="zf"/ };
const strip = (h) => h.replace(/<style>[\s\S]*?<\/style>/, '');
const render = async (cfg) => { const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen(); return el; };
(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  let leak = 0, unstable = 0, bad = 0;
  for (const [n, item] of cards.entries()) {
    let cfg = item.card;
    if (item.wrapper) { const vars = E.evalVariables(item.wrapper.variables, hass); cfg = E.resolveTemplates(cfg, vars, hass); }
    const el = await render(Object.assign({}, cfg, { analysis: true }));
    const h1 = strip(el.shadowRoot.innerHTML);
    el._draw(); const h2 = strip(el.shadowRoot.innerHTML);
    if (h1 !== h2) unstable++;
    if (/NaN|undefined|Infinity/.test(h1)) bad++;
    const hits = Object.keys(marker).filter((k) => marker[k].test(h1));
    const plain = strip((await render(cfg)).shadowRoot.innerHTML);
    if (Object.values(marker).some((r) => r.test(plain))) leak++;
    const conn = (cfg.series || []).some((s) => s.stroke_width === 0 && s.type === 'line') ? ` dots-line:${/opacity="\.6"\/>/.test(plain)}` : '';
    console.log(`#${String(n).padStart(2)} ${item.src.slice(0, 12).padEnd(12)} ${String((cfg.header || {}).title || '').padEnd(46)} ${hits.join(',') || '-'}${conn}`);
  }
  console.log(`without analysis flag, effects shown: ${leak} | redraw differs: ${unstable} | NaN/undefined: ${bad}`);
  // the strategy: only the analysis view's charts get the flag
  const lc = { views: [{ path: 'analysis', sections: [{ cards: [{ type: 'custom:apexcharts-card', series: [] }, { type: 'history-graph', entities: ['sensor.x'] }] }] }, { path: 'what-if', sections: [{ cards: [{ type: 'custom:apexcharts-card', series: [] }] }] }] };
  if (!MIRROR) console.log('strategy: skipped (the mirror strategy is mockup only)'); else {
  const out = await MIRROR.generate({ sources: [{ source: 'x', prefix: 'P · ', path: 'p' }] }, Object.assign({}, hass, { callWS: async () => lc }));
  console.log('strategy flags:', out.views.map((v) => `${v.path}=${v.sections[0].cards.map((c) => c.analysis === true).join('/')}`).join(' '));
  }
  // demo section
  const dv = E.demoView(), sec = dv.sections.find((s) => s.cards.some((c) => c.type === 'heading' && c.heading === 'Analyse'));
  for (const c of sec.cards.filter((x) => x.type === `custom:${PREFIX}-demo-card`)) {
    const st = E.demoStates('solar');
    const el = new defined[tag('chart-card')](); el.setConfig(c.card); el.hass = Object.assign({}, hass, { states: st, callWS: async (m) => E.demoHistory(m) }); await el._regen();
    const h = strip(el.shadowRoot.innerHTML);
    const lab = [...h.matchAll(/<text[^>]*>([^<]*(?:gns\.|kWh|kr)[^<]*)<\/text>/g)].map((m) => m[1]).filter((t) => /gns|,/.test(t)).slice(0, 4);
    console.log(`demo ${c.card.header.title.padEnd(40)} ${Object.keys(marker).filter((k) => marker[k].test(h)).join(',')} | labels: ${lab.join(' / ')}`);
  }
})();
