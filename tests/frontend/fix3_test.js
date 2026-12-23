// Zoom tabs per template chart, the three review fixes: last year's column inside the axis, live sensors from the status
// card, and the fitted x map (a window that does not start at a whole unit).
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
const E = helperOf(ctx);
const tabs = (h) => [...h.matchAll(/<button data-z="(\d+)" aria-pressed="(true|false)">([^<]*)</g)].map((m) => `${m[3]}${m[2] === 'true' ? '*' : ''}`).join(' | ');
const cache = {};
const drives = Array.from({ length: 30 }, (_, i) => ({ temp: -6 + (i * 7) % 30, km_per_kwh: 4.3 + ((i * 7) % 30) * 0.08 }));
const months = Array.from({ length: 24 }, (_, i) => { const d = new Date(); const m = new Date(d.getFullYear(), d.getMonth() - 23 + i, 15); return { month: `${m.getFullYear()}-${String(m.getMonth() + 1).padStart(2, '0')}`, savings: 50, savings_home: 40, savings_sale: 10, wear: 5, charged_grid: 60, charged_solar: 40, home: 300, solar_home: 90, battery_home: 80, grid_home: 130, grid: 70, solar: 30, powerwall: 20, public: 5 }; });
const states = new Proxy({}, { get: (o, k) => (k in o ? o[k] : (typeof k === 'string' && k.includes('.') ? (cache[k] = cache[k] || { entity_id: k, state: '1', attributes: { price_chart: [], months, drives, battery_forecast: [], charge_plan: [] } }) : undefined)), has: () => true, ownKeys: (o) => Reflect.ownKeys(o) });
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true } };
const render = async (cfg, hs) => { const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hs || hass; await el._regen(); return el; };
(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  for (const [n, item] of cards.entries()) {
    let cfg = item.card; if (item.wrapper) { try { cfg = E.resolveTemplates(cfg, E.evalVariables(item.wrapper.variables, hass), hass); } catch (e) { console.log('   wrapper', e.message); } }
    if (!Array.isArray(cfg.series)) { console.log(`#${n} (no series)`); continue; }
    const el = await render(Object.assign({}, JSON.parse(JSON.stringify(cfg).replace(/@@forecast_span@@/g, '96h')), { analysis: true }));
    console.log(`#${String(n).padStart(2)} ${String(cfg.graph_span || '').padEnd(6)} ${String((cfg.header || {}).title || '').slice(0, 40).padEnd(40)} ${tabs(el.shadowRoot.innerHTML) || '-'}`);
  }
  for (const lang of ['da', 'en', 'de', 'pl', 'uk', 'nl', 'sv', 'nb', 'fr', 'fi', 'es', 'it']) {
    const out = [];
    for (const gs of ['72h', '31d', '400d']) { const el = await render({ graph_span: gs, series: [{ entity: 'sensor.x', data_generator: 'return [[Date.now(), 1]];' }] }, Object.assign({}, hass, { locale: { language: lang } })); out.push(tabs(el.shadowRoot.innerHTML)); }
    console.log(`zoom ${lang}: ${out.join('  //  ')}`);
  }
  // a 7-day zoom on a 31-day chart that ends now: the window ends at now
  const h31 = await render({ graph_span: '31d', series: [{ entity: 'sensor.x', type: 'line', data_generator: 'return Array.from({ length: 31 }, (_, i) => [Date.now() - i * 864e5, i]);' }] });
  h31._zoom = 7 * 864e5; h31._draw(); console.log('31d zoom 7 dage:', htmlText((h31.shadowRoot.innerHTML.match(/<div class="foot"><span>([\s\S]*?)<\/span><span>/) || [])[1]).replace(/\s+/g, ' ').trim());
  // ghost: the month a year ago is larger than this year; the axis must reach it
  const gen = (big) => `const d = new Date(); return Array.from({ length: 24 }, (_, i) => { const m = new Date(d.getFullYear(), d.getMonth() - 23 + i, 15, 12); return [m.getTime(), i === ${big} ? 900 : 100]; });`;
  const g = await render({ analysis: true, graph_span: '400d', span: { end: 'month' }, yaxis: [{ decimals: 0 }], series: [{ entity: 'sensor.x', type: 'column', data_generator: gen(1) }] });
  const gh = g.shadowRoot.innerHTML, axisTop = Math.max(...[...gh.matchAll(/class="ax" text-anchor="end">([\d.,]+)</g)].map((m) => Number(m[1].replace(/\./g, '').replace(',', '.'))));
  const ghostY = Math.min(...[...gh.matchAll(/class="ghost" x="[^"]*" y="([\d.]+)"/g)].map((m) => Number(m[1])));
  console.log('ghost: axis top', axisTop, '| highest ghost outline y', ghostY, '(plot top about 8)');
  // live sensors: the battery sensor in the status card wins over another one earlier on the dashboard
  const st2 = { 'sensor.other_car_battery': { entity_id: 'sensor.other_car_battery', state: '20', attributes: { unit_of_measurement: '%', device_class: 'battery' } },
    'sensor.my_car_battery': { entity_id: 'sensor.my_car_battery', state: '62', attributes: { unit_of_measurement: '%', device_class: 'battery' } },
    'sensor.cjp_tesla_current_charging_rule': { entity_id: 'sensor.cjp_tesla_current_charging_rule', state: 'x', attributes: {} } };
  const lc = { views: [{ path: 'overview', cards: [{ type: 'entities', entities: ['sensor.other_car_battery'] }, { type: 'entities', entities: ['sensor.cjp_tesla_current_charging_rule', 'sensor.my_car_battery'] }] }, { path: 'analysis', cards: [{ type: 'custom:apexcharts-card', series: [] }] }] };
  if (!MIRROR) console.log('strategy: skipped (the mirror strategy is mockup only)'); else {
  const out = await MIRROR.generate({ sources: [{ source: 'x' }] }, { states: st2, callWS: async () => lc });
  console.log('live soc:', JSON.stringify(out.views[1].cards[0].live));
  }
  // the x map with a window that does not start at a whole unit: the drive temperature chart opened 30 minutes in
  const c24 = cards[24].card, el24 = await render(Object.assign({}, c24, { analysis: true, span: { start: 'day', offset: '30m' } }), Object.assign({}, hass, { states: new Proxy({ 'weather.x': { entity_id: 'weather.x', state: 'c', attributes: { temperature: 4 } } }, { get: (o, k) => (k in o ? o[k] : states[k]), has: () => true, ownKeys: (o) => Reflect.ownKeys(o) }) }));
  const [ws, we] = el24._win, xf = new Function(`return ${c24.apex_config.xaxis.labels.formatter.replace(/^EVAL:/, '')}`)();
  // the marker's x back to time with the chart's own scale (x0..x1 over the window), then to °C without rounding
  const h24 = el24.shadowRoot.innerHTML, xm = Number((h24.match(/class="you"><line x1="([\d.]+)"/) || [])[1]);
  const gridXs = [...h24.matchAll(/<line x1="([\d.]+)" x2="([\d.]+)" y1="[\d.]+" y2="[\d.]+" class="grid"/g)][0];
  const x0 = Number(gridXs[1]), x1 = Number(gridXs[2]), t = ws + ((xm - x0) / (x1 - x0)) * (we - ws);
  const b = new Date(); b.setHours(0, 0, 0, 0);
  console.log('x map: window', xf(ws, ws), '→', xf(we, we), '| marker label', (h24.match(/class="you">[\s\S]*?<text[^>]*>([^<]*)</) || [])[1], '| marker sits at', ((t - b.getTime()) / 36e5 - 30).toFixed(2), '°C (exact 4.00)');
})();
