// The generated presets (tools/gen_presets.py) against the charts of the dashboard the integration builds: a preset card with the options the
// builder used must give the same chart as the generated dashboard (series, axes, texts, sensors, code). The cases come from
// tests/test_generated_presets.py: node generated_parity.js <cards file> <cases.json>.
const fs = require('fs');
const vm = require('vm');
const [file, casesFile] = process.argv.slice(2);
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
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, navigator: { language: 'en' } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const api = ctx[`__${PREFIX}Cards`];
const cases = JSON.parse(fs.readFileSync(casesFile, 'utf8'));

let bad = 0, count = 0;
const norm = (v) => JSON.parse(JSON.stringify(v));
const diff = (a, b, path = '') => {
  if (a === b) return null;
  if (typeof a !== typeof b || a === null || b === null || typeof a !== 'object') return `${path}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`;
  if (Array.isArray(a) !== Array.isArray(b)) return `${path}: array and object`;
  if (Array.isArray(a) && a.length !== b.length) return `${path}: ${a.length} items != ${b.length} items (${JSON.stringify(a.map((x) => x && x.entity || x && x.name || ''))} != ${JSON.stringify(b.map((x) => x && x.entity || x && x.name || ''))})`;
  for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) {
    if (!(k in a)) return `${path}.${k}: only in the dashboard`;
    if (!(k in b)) return `${path}.${k}: only in the preset`;
    const d = diff(a[k], b[k], `${path}.${k}`);
    if (d) return d;
  }
  return null;
};
const short = (s) => (s.length > 360 ? `${s.slice(0, 360)}...` : s);

// a plan of n hours ahead, as the plan sensor publishes it (an ISO time with its time zone per hour)
const flowFor = (n) => Array.from({ length: n }, (_, i) => ({ hour: new Date(Math.floor(Date.now() / 3600000) * 3600000 + (i + 1) * 3600000).toISOString(), battery_level: 50 }));
for (const sc of cases.scenarios) {
  const hass = { states: {}, entities: {}, locale: { language: sc.language }, config: { unit_system: { length: sc.length || 'km' } }, themes: { darkMode: false } };
  for (const id of sc.sensors) { hass.states[id] = { entity_id: id, state: 'ok', attributes: {} }; hass.entities[id] = { platform: cases.domain }; }
  const names = Object.keys(api.presets);
  // every chart of the template is a preset, and every preset a chart of the template
  const missing = sc.charts.map((c) => c.preset).filter((n) => !names.includes(n)), extra = names.filter((n) => !sc.charts.some((c) => c.preset === n) && !(sc.unbuildable || []).includes(n));
  count++;
  if (missing.length || extra.length) { bad++; console.log(`FAILED ${sc.name}: presets and charts differ`, { missing, extra }); }
  // the visual editor in this language: every preset and every option has its text (not the bare key)
  ctx.navigator.language = sc.language;
  const form = api.cardForm('chart');
  const bare = [];
  for (const o of form.schema.find((x) => x.name === 'preset').selector.select.options) if (!o.label || o.label === o.value || /@@|\{valuta|\{distance/.test(o.label)) bare.push(`preset ${o.value}: ${o.label}`);
  for (const f of form.schema) if (!form.computeLabel(f) || form.computeLabel(f) === f.name) bare.push(`label ${f.name}`);
  for (const p of Object.values(api.presets)) for (const o of p.options || []) if (!form.computeHelper({ name: o.name })) bare.push(`help ${o.name}`);
  count++;
  if (bare.length) { bad++; console.log(`FAILED ${sc.name}: the visual editor lacks texts: ${bare.join('; ')}`); } else console.log(`ok     ${sc.name} the visual editor has its texts`);
  // the way of the visual editor: only the preset is chosen, the card finds the sensor itself, and the period of a plan chart comes from the plan
  const withPlan = () => {
    const h = JSON.parse(JSON.stringify(hass));
    for (const id of sc.sensors) if (id.endsWith('_powerwall_action')) h.states[id].attributes.battery_level_flow = flowFor(sc.flowHours);
    return h;
  };
  for (const c of sc.charts) {
    count++;
    if (!api.presets[c.preset]) continue;
    const needsPlan = JSON.stringify(api.presets[c.preset].config).includes('@@forecast_span@@');
    const gh = withPlan(), opts = Object.assign({}, c.options);
    delete opts.graph_span;
    let viaForm = null, e1 = null, viaName = null;
    try { viaForm = api.expandPreset(Object.assign({ preset: c.preset }, opts), gh, {}); } catch (e) { e1 = e.message; }
    if (e1) { bad++; console.log(`FAILED ${sc.name} ${c.preset} (only the preset chosen): ${e1}`); }
    else {
      // the same chart with the sensor and the period named: what the form found is what a card with them gives
      viaName = api.expandPreset(Object.assign({ preset: c.preset, entity: c.entity }, opts, needsPlan ? { graph_span: viaForm.graph_span } : {}), gh, {});
      const d = diff(norm(viaForm), norm(viaName));
      const span = needsPlan ? String(viaForm.graph_span) : '';
      if (d) { bad++; console.log(`FAILED ${sc.name} ${c.preset} (only the preset chosen): ${short(d)}`); }
      else if (needsPlan && span !== `${Math.max(sc.flowHours, 12)}h`) { bad++; console.log(`FAILED ${sc.name} ${c.preset}: the period follows the plan: ${span} for ${sc.flowHours} hours`); }
    }
    count++;
    const meta = {};
    let out, err = null;
    try { out = api.expandPreset(Object.assign({ preset: c.preset, entity: c.entity }, c.options), hass, meta); } catch (e) { err = e.message; }
    if (err) { bad++; console.log(`FAILED ${sc.name} ${c.preset}: ${err}`); continue; }
    const got = api.presets[c.preset].template ? meta.raw : out;
    const d = diff(norm(got), norm(c.expected));
    if (d) { bad++; console.log(`FAILED ${sc.name} ${c.preset}: ${short(d)}`); } else console.log(`ok     ${sc.name} ${c.preset}`);
    if (api.presets[c.preset].template && (!out || !Array.isArray(out.series))) { bad++; console.log(`FAILED ${sc.name} ${c.preset}: the template gave no chart`, out && Object.keys(out)); }
  }
}
// a plan that arrives after the card: the card says so and builds the chart when the plan sensor changes
const first = cases.scenarios[0], planned = first.charts.find((c) => JSON.stringify(api.presets[c.preset].config).includes('@@forecast_span@@'));
if (planned) {
  const mk = (flow) => {
    const h = { states: {}, entities: {}, locale: { language: first.language }, config: { unit_system: { length: 'km' } }, themes: { darkMode: false } };
    for (const id of first.sensors) { h.states[id] = { entity_id: id, state: 'ok', attributes: id.endsWith('_powerwall_action') && flow ? { battery_level_flow: flow } : {} }; h.entities[id] = { platform: cases.domain }; }
    return h;
  };
  const card = new defined[tag('chart-card')]();
  card.setConfig({ preset: planned.preset, entity: planned.entity });
  card.hass = mk(null);
  count++;
  if (card._cfg || !/forecast|prognose|plan/i.test(card.shadowRoot.innerHTML)) { bad++; console.log('FAILED a plan chart without a plan says so', card.shadowRoot.innerHTML.slice(0, 160)); } else console.log('ok     a plan chart without a plan says so');
  card.hass = mk(flowFor(first.flowHours));
  count++;
  if (!card._cfg) { bad++; console.log('FAILED the plan chart is built when the plan arrives', card._err); } else console.log('ok     the plan chart is built when the plan arrives');
}
// what a chart cannot be built without is asked for by name (the preset's `need`: the sensor of its series, the unit its title names)
{
  const h0 = { states: {}, entities: {}, locale: { language: 'en' }, config: { currency: 'EUR', unit_system: { length: 'km' } }, themes: { darkMode: false } };
  for (const id of first.sensors) { h0.states[id] = { entity_id: id, state: 'ok', attributes: {} }; h0.entities[id] = { platform: cases.domain }; }
  const withPlan0 = () => { const h = JSON.parse(JSON.stringify(h0)); for (const id of first.sensors) if (id.endsWith('_powerwall_action')) h.states[id].attributes.battery_level_flow = flowFor(first.flowHours); return h; };
  const needing = first.charts.filter((c) => (api.presets[c.preset].need || []).length);
  count++;
  if (!needing.length) { bad++; console.log('FAILED no preset names what it needs'); }
  let wrong = [];
  for (const c of needing) for (const k of api.presets[c.preset].need) {
    const opts = Object.assign({}, c.options); delete opts[k];
    let msg = null;
    const bare = withPlan0();
    delete bare.config.currency; // (without a unit of its own, Home Assistant's currency would stand in for the price unit)
    try { api.expandPreset(Object.assign({ preset: c.preset, entity: c.entity }, opts), bare, {}); } catch (e) { msg = e.message; }
    const label = (api.presetTxt.en[`opt_${k}`] || api.presetTxt.en[`form_${k}`] || api.presetTxt.en[`live_${k}`] || '');
    if (!msg || !label || !msg.includes(label)) wrong.push(`${c.preset} without ${k}: ${msg}`);
  }
  if (wrong.length) { bad++; console.log(`FAILED a chart without what it needs asks for it: ${wrong.join('; ')}`); } else console.log('ok     a chart without what it needs asks for it');
  // a template chart is evaluated: nothing of its ${} is left in what the card shows
  count++;
  const left = [];
  for (const c of first.charts) {
    if (!api.presets[c.preset].template) continue;
    const o = api.expandPreset(Object.assign({ preset: c.preset, entity: c.entity }, c.options), withPlan0(), {});
    const shown = JSON.stringify([o.graph_span, o.header, (o.series || []).map((s) => s.name)]);
    if (shown.includes('${') || o.type === 'conditional') left.push(c.preset);
  }
  if (left.length) { bad++; console.log(`FAILED a template chart still has template text: ${left.join(', ')}`); } else console.log('ok     a template chart is evaluated');
  // the price unit: the card's own, else Home Assistant's currency, else none
  const priced = first.charts.find((c) => { const P = api.presets[c.preset], j = JSON.stringify(P.config); return (P.options || []).some((o) => o.name === 'price_unit') && !(P.need || []).includes('price_unit') && j.includes('@@valuta') && !j.includes('@@forecast_span@@'); });
  if (priced) {
    const text = (opts) => { const m = {}; const o = api.expandPreset(Object.assign({ preset: priced.preset, entity: priced.entity }, priced.options, opts), withPlan0(), m); return { all: JSON.stringify(m.raw || o), head: JSON.stringify(((m.raw && m.raw.card) || o).header || {}) }; };
    const none = text({ price_unit: '' }), own = text({ price_unit: 'ct' });
    const savedCurrency = h0.config.currency;
    delete h0.config.currency;
    const nothing = text({ price_unit: '' });
    h0.config.currency = savedCurrency;
    count++;
    // the card's own unit, else Home Assistant's currency (a symbol), else the numbers only (no brackets left empty)
    if (!none.all.includes('@@') && none.all.includes('€') && own.all.includes('ct') && !own.all.includes('€')
      && !nothing.all.includes('@@') && !nothing.all.includes('€') && !nothing.all.includes('EUR') && !/\(\s*\)/.test(nothing.head) && !nothing.all.includes('{valuta')) console.log("ok     the price unit is the card's own, else the currency of Home Assistant"); else { bad++; console.log(`FAILED the price unit is the card's own, else the currency ${priced.preset} ${JSON.stringify({ a: none.all.includes('@@'), b: none.all.includes('€'), c: own.all.includes('ct'), d: own.all.includes('€'), e: nothing.all.includes('@@'), f: nothing.all.includes('€'), g: nothing.all.includes('EUR'), h: /\(\s*\)/.test(nothing.head), i: nothing.all.includes('{valuta'), head: nothing.head.slice(0, 120) })}`); }
  } else { count++; console.log("ok     the price unit is the card's own (no chart without one in this integration)"); }
  // a plan that is no longer ahead is an error, not a default
  const stale = first.charts.find((c) => JSON.stringify(api.presets[c.preset].config).includes('@@forecast_span@@'));
  if (stale) {
    const h = JSON.parse(JSON.stringify(h0));
    for (const id of first.sensors) if (id.endsWith('_powerwall_action')) h.states[id].attributes.battery_level_flow = [{ hour: new Date(Date.now() - 7200000).toISOString(), battery_level: 50 }];
    let msg = null;
    try { api.expandPreset({ preset: stale.preset, entity: stale.entity }, h, {}); } catch (e) { msg = e.message; }
    count++;
    if (msg && /forecast|prognose|plan/i.test(msg)) console.log('ok     a plan that has ended is an error'); else { bad++; console.log('FAILED a plan that has ended is an error', msg); }
  }
  // a card that was a preset and becomes a chart of its own keeps nothing of the preset (the card editor reuses the element)
  const el1 = new defined[tag('chart-card')]();
  el1.setConfig({ preset: first.charts[0].preset });
  el1.hass = { states: {}, entities: {}, locale: { language: 'en' }, themes: { darkMode: false } };
  el1.setConfig({ graph_span: '24h', series: [{ entity: 'sensor.x', data_generator: 'return [];' }] });
  el1.hass = Object.assign({}, el1._h, { entities: { changed: true } });
  count++;
  if (!el1._presetCfg && !el1._presetSrc && el1._cfg && el1._cfg.series.length === 1 && !el1._err) console.log('ok     a chart of its own replaces a preset'); else { bad++; console.log('FAILED a chart of its own replaces a preset', { err: el1._err, preset: !!el1._presetCfg }); }
}
console.log(`${count} checks, ${bad} FAILED`);
process.exitCode = bad ? 1 : 0;
