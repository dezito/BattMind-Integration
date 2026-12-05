// The new analysis features on the template charts with realistic attribute shapes: where each one appears, that
// nothing appears without the analysis flag, that a redraw gives the same markup, and no NaN/undefined.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile, only] = process.argv.slice(2);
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
const H = 36e5, DAY = 864e5, now = Date.now();
const pad = (n) => String(n).padStart(2, '0');
const loc = (t) => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}`; };
const ym = (t) => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}`; };
const hours = Array.from({ length: 150 }, (_, i) => { const t = now - 72 * H + i * H, o = { t: loc(t), real: t <= now ? 2 + Math.sin(i / 5) : null }; for (let k = 1; k <= 7; k++) o['d' + k] = 2 + Math.sin(i / 5 + k * 0.1) + k * 0.03; o.corrected = 2.05 + Math.sin(i / 5); return o; });
const days = Array.from({ length: 30 }, (_, i) => { const o = { date: loc(now - (30 - i) * DAY).slice(0, 10) }; for (let k = 1; k <= 7; k++) o['d' + k] = Math.sin(i / 3 + k) * 0.3; return o; });
const months = Array.from({ length: 24 }, (_, i) => { const d = new Date(); const m = new Date(d.getFullYear(), d.getMonth() - 23 + i, 15); return { month: ym(m), savings: 50 + i, savings_home: 40 + (i % 5), savings_sale: 10 + (i % 3), wear: 5, charged: 100, charged_grid: 60 + i, charged_solar: 40, discharged: 90, cycles: 9, home: 300, solar_home: 90, battery_home: 80, grid_home: 130, grid: 70 + i, solar: 30, powerwall: 20, public: 5 }; });
const capacity_months = []; for (let i = 0; i < 6; i++) for (const g of ['< 2,5 kW', '2,5-4 kW', '4-7 kW', '> 7 kW']) capacity_months.push({ month: ym(now - (5 - i) * 30 * DAY), group: g, kwh_per_percent: 0.7 - i * 0.002 + (g.length % 3) * 0.01, segments: 4 });
const attrs = {
  price_forecast: { hours, days }, months, capacity_months, price_chart: [], battery_forecast: [], charge_plan: [],
  drives: Array.from({ length: 40 }, (_, i) => ({ time: loc(now - i * DAY), temp: -5 + (i * 7) % 30, km: 30, kwh: 6, km_per_kwh: 4.3 + ((i * 7) % 30) * 0.08 + ((i * 13) % 7) * 0.1 })),
  temperature_bins: [{ from: -10, to: 0, km_per_kwh: 3.9 }, { from: 0, to: 10, km_per_kwh: 4.6 }, { from: 10, to: 20, km_per_kwh: 5.3 }], temperature_fit: { per_degree: 0.081 },
  segments: Array.from({ length: 12 }, (_, i) => ({ phases: 3, kw: 2 + (i * 5) % 9, loss: 0.08 + ((i * 3) % 5) * 0.01 })), curve: { 3: [{ kw: 2, loss: 0.12 }, { kw: 6, loss: 0.09 }, { kw: 11, loss: 0.08 }] },
  bands: [20, 30, 40, 50, 60, 70, 80, 90].map((s) => ({ phases: 3, soc_start: s, observed_kw: 11 - (s > 70 ? (s - 70) / 5 : 0), cap_kw: null })),
  efficiency_curves: { charging: [{ power: 500, efficiency: 90 }, { power: 3000, efficiency: 95 }, { power: 5000, efficiency: 93 }], discharging: [{ power: 500, efficiency: 88 }, { power: 5000, efficiency: 94 }], measured: {} },
};
const base = {
  'sensor.battmind_current_charging_rule': { state: 'x', attributes: {} }, 'sensor.cjp_current_charging_rule': { state: 'x', attributes: {} },
  'sensor.cjp_charging_watts': { entity_id: 'sensor.cjp_charging_watts', state: '7400', attributes: { unit_of_measurement: 'W' } },
  'sensor.house_battery_power': { entity_id: 'sensor.house_battery_power', state: '-2300', attributes: { unit_of_measurement: 'W', device_class: 'power' } },
  'sensor.car_battery_level': { entity_id: 'sensor.car_battery_level', state: '62', attributes: { unit_of_measurement: '%', device_class: 'battery' } },
  'weather.home': { entity_id: 'weather.home', state: 'cloudy', attributes: { temperature: 3.9 } },
};
const cache = {};
const states = new Proxy(base, { get: (o, k) => (k in o ? o[k] : (typeof k === 'string' && k.includes('.') ? (cache[k] = cache[k] || { entity_id: k, state: '1', attributes: attrs }) : undefined)), has: () => true, ownKeys: (o) => Reflect.ownKeys(o) });
// a real CJP car has a prefix after cjp_ (cjp_tesla_...): the templates' sensor.cjp_ ids are renamed for the CJP checks
base['sensor.cjp_tesla_current_charging_rule'] = { state: 'x', attributes: {} };
base['sensor.cjp_tesla_charging_watts'] = { entity_id: 'sensor.cjp_tesla_charging_watts', state: '7400', attributes: { unit_of_measurement: 'W' } };
const tesla = (cfg) => JSON.parse(JSON.stringify(cfg).replace(/sensor\.cjp_/g, 'sensor.cjp_tesla_'));
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true } };
const marker = { shade: /class="shade"/, evt: /class="evt"/, hm: /class="hm"/, trend: /class="trend"/, proj: /class="proj"/, fan: /class="fan"/, you: /class="you"/, ghost: /class="ghost"/, kpt: /class="kpt"/, peaks: /class="pk"/, zf: /class="zf"/, avg: /class="avg"/ };
const strip = (h) => h.replace(/<style>[\s\S]*?<\/style>/, '');
const render = async (cfg) => { const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen(); return el; };
(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  let leak = 0, unstable = 0, bad = 0;
  for (const [n, item] of cards.entries()) {
    if (only && !only.split(',').includes(String(n))) continue;
    let cfg = item.src.startsWith('cable') ? tesla(item.card) : item.card;
    if (item.wrapper) { const vars = E.evalVariables(item.wrapper.variables, hass); cfg = E.resolveTemplates(cfg, vars, hass); }
    const el = await render(Object.assign({}, cfg, { analysis: true, live: { soc: 'sensor.car_battery_level', battery_power: 'sensor.house_battery_power' } }));
    const h1 = strip(el.shadowRoot.innerHTML); el._draw(); const h2 = strip(el.shadowRoot.innerHTML);
    if (h1 !== h2) unstable++;
    const b = /NaN|undefined|Infinity/.exec(h1); if (b) { bad++; console.log('   BAD', h1.slice(Math.max(0, b.index - 150), b.index + 40)); }
    const plain = strip((await render(cfg)).shadowRoot.innerHTML);
    const leaked = ['fan', 'you', 'ghost', 'kpt', 'hm', 'trend', 'proj'].filter((k) => marker[k].test(plain)); if (leaked.length) leak++;
    const hits = Object.keys(marker).filter((k) => marker[k].test(h1));
    const you = (h1.match(/class="you">[\s\S]*?<text[^>]*>([^<]*)</) || [])[1];
    const tiles = [...h1.matchAll(/<div class="d">([^<]*)<\/div>/g)].map((m) => m[1]).slice(0, 2);
    console.log(`#${String(n).padStart(2)} ${String((cfg.header || {}).title || '').slice(0, 44).padEnd(44)} ${hits.join(',') || '-'}${you ? ` | you: ${you}` : ''}${tiles.length ? ` | tiles: ${tiles.join(' / ')}` : ''}${leaked.length ? ` | LEAK ${leaked}` : ''}`);
  }
  console.log(`without the analysis flag: ${leak} | redraw differs: ${unstable} | NaN/undefined: ${bad}`);
  // live value change only redraws
  const c13 = cards[13].card, el = await render(Object.assign({}, c13, { analysis: true, live: { battery_power: 'sensor.house_battery_power' } }));
  let regens = 0; const orig = el._regen.bind(el); el._regen = async () => { regens++; return orig(); };
  const st2 = Object.assign({}, base, { 'sensor.house_battery_power': Object.assign({}, base['sensor.house_battery_power'], { state: '-3100' }) });
  el.hass = Object.assign({}, hass, { states: new Proxy(st2, { get: (o, k) => (k in o ? o[k] : states[k]), has: () => true, ownKeys: (o) => Reflect.ownKeys(o) }) });
  console.log('efficiency chart after a battery power change: regens', regens, '| label', (strip(el.shadowRoot.innerHTML).match(/class="you">[\s\S]*?<text[^>]*>([^<]*)</) || [])[1]);
  // strategy: live entities picked from the dashboard
  const lc = { views: [{ path: 'analysis', sections: [{ cards: [{ type: 'entities', entities: ['sensor.car_battery_level', 'sensor.house_battery_power', 'sensor.cjp_charging_watts'] }, { type: 'custom:apexcharts-card', series: [] }] }] }] };
  if (!MIRROR) console.log('strategy: skipped (the mirror strategy is mockup only)'); else {
  const out = await MIRROR.generate({ sources: [{ source: 'x' }] }, Object.assign({}, hass, { callWS: async () => lc }));
  console.log('strategy live:', JSON.stringify(out.views[0].sections[0].cards[1].live));
  }
})();
