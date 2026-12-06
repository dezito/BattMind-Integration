// Batch 3: the calendar card (demo and edge cases), the strategy inserting it, the synced cursor, shade and event pins.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
const listeners = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
}
class CustomEvent { constructor(type, init) { this.type = type; this.detail = (init || {}).detail; } }
const ctx = { HTMLElement, CustomEvent, ResizeObserver: class { observe() {} disconnect() {} }, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, error: (...a) => console.log('ERR', ...a), warn() {} }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval() {},
  addEventListener: (t, f) => { (listeners[t] = listeners[t] || []).push(f); }, removeEventListener: (t, f) => { listeners[t] = (listeners[t] || []).filter((x) => x !== f); }, dispatchEvent: (ev) => { for (const f of listeners[ev.type] || []) f(ev); return true; } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
if (PREFIX === 'cjp') { console.log('skipped: BattMind-only checks (solar charging, gauge sky, calendar, savings tiles)'); process.exit(0); }
const E = helperOf(ctx);
const strip = (h) => h.replace(/<style>[\s\S]*?<\/style>/, '');
(async () => {
  const st = E.demoStates('solar');
  const hass = { states: st, locale: { language: 'da' }, themes: { darkMode: true }, callWS: async (m) => E.demoHistory(m) };
  // calendar
  const cal = new defined[tag('calendar-card')](); cal.setConfig({ entity: 'sensor.battmind_demo_analysis', attribute: 'scores', value_key: 'saved', unit: ' kr' }); cal.hass = hass;
  const ch = strip(cal.shadowRoot.innerHTML);
  console.log('calendar: cells', (ch.match(/class="cal"/g) || []).length, '| red', (ch.match(/#ef4444 \d+%/g) || []).length, '| grey', (ch.match(/var\(--em-line\)/g) || []).length, '| months', [...ch.matchAll(/class="mo">([^<]*)</g)].map((m) => m[1]).join(','), '| weekdays', [...ch.matchAll(/class="wd">([^<]*)</g)].map((m) => m[1]).join(''), '| NaN', /NaN|undefined/.test(ch));
  console.log('   footer:', htmlText((ch.match(/<div class="calf">([\s\S]*?)<span class="lgd">/) || [])[1], ''));
  const first = (ch.match(/<title>([^<]*)<\/title>/) || [])[1]; console.log('   first cell title:', first);
  const cal2 = new defined[tag('calendar-card')](); cal2.setConfig({ entity: 'sensor.none' }); cal2.hass = hass; console.log('   no data:', htmlText(strip(cal2.shadowRoot.innerHTML)).replace(/\s+/g, ' ').trim());
  const hasMoreInfo = /hass-more-info/.test(fs.readFileSync(file, 'utf8')); console.log('   registered:', !!defined[tag('calendar-card')], ctx.customCards.some((c) => c.type === 'em-calendar-card'), hasMoreInfo);
  // strategy inserts the calendar after the savings chart on the analysis view only
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  const sav = cards[4].card;
  const lc = { views: [{ path: 'analysis', sections: [{ cards: [{ type: 'heading' }, sav, { type: 'markdown' }] }] }, { path: 'overview', sections: [{ cards: [sav] }] }] };
  if (!MIRROR) console.log('strategy: skipped (the mirror strategy is mockup only)'); else {
  const out = await MIRROR.generate({ sources: [{ source: 'x' }] }, Object.assign({}, hass, { callWS: async () => lc }));
  console.log('strategy: analysis cards', out.views[0].sections[0].cards.map((c) => c.type.replace('custom:', '')).join(' > '), '| overview', out.views[1].sections[0].cards.map((c) => c.type.replace('custom:', '')).join(' > '));
  console.log('   calendar config:', JSON.stringify(out.views[0].sections[0].cards[2]));
  }
  // synced cursor between two time charts, not to an x-quantity chart
  const mk = (cfg) => { const el = new defined[tag('chart-card')](); const cur = { style: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }; const plot = { addEventListener() {}, getBoundingClientRect: () => ({ left: 0, width: 400 }) }; el.shadowRoot.querySelector = (q) => (q === '.plot' ? plot : q === '#cur' ? cur : null); el.setConfig(cfg); el.hass = hass; el.connectedCallback(); return { el, cur, plot }; };
  const dv = E.demoView(), dc = dv.sections.flatMap((s) => s.cards).filter((c) => c.type === `custom:${PREFIX}-demo-card`);
  const timeline = dc.find((c) => /(Bilens batteri|Batteriniveau) · nat/.test((c.card.header || {}).title || '')).card, plan = dc.find((c) => /^Plan/.test((c.card.header || {}).title || '')).card, here = dc.find((c) => /du er her/.test((c.card.header || {}).title || '')).card;
  const A = mk(timeline), B = mk(plan), C = mk(here);
  for (const x of [A, B, C]) { await x.el._regen(); x.plot._emK = { vs: x.el._win[0], ve: x.el._win[1], X: (t) => (t - x.el._win[0]) / 1e6 }; }
  A.el._timeAxis && A.el._sendCursor(Date.now());
  console.log('sync: plan cursor', B.cur.style.opacity, B.cur.attrs.transform ? 'moved' : '-', '| x-quantity chart cursor', C.cur.style.opacity === undefined ? 'untouched' : C.cur.style.opacity, '| sender itself', A.cur.style.opacity === undefined ? 'untouched' : A.cur.style.opacity);
  A.el._sendCursor(null); console.log('   after leave: plan cursor', B.cur.style.opacity);
  B.el.disconnectedCallback(); A.el._sendCursor(Date.now()); B.cur.style.opacity = 'x'; A.el._sendCursor(Date.now()); console.log('   after disconnect: plan cursor', B.cur.style.opacity);
  // shade and event pins on the demo time line
  const th = strip(A.el.shadowRoot.innerHTML);
  console.log('timeline: shade bands', (th.match(/class="shade"/g) || []).length, '| pins', [...th.matchAll(/class="evt"[\s\S]*?(?:<text[^>]*>([^<]*)<|<\/g>)/g)].map((m) => m[1] || '(no label)').join(', '));
  const eg = dc.find((c) => /Energi pr\. dag/.test((c.card.header || {}).title || '')).card, Eg = mk(eg); await Eg.el._regen();
  console.log('14-day columns: weekend bands', (strip(Eg.el.shadowRoot.innerHTML).match(/class="shade"/g) || []).length);
  // departures on a CJP chart
  st['sensor.cjp_demo_analysis'] = { entity_id: 'sensor.cjp_demo_analysis', state: '1', attributes: { departures: [{ date: new Date(Date.now() - 864e5).toISOString().slice(0, 10), time: '07:30', level: 82, met: true }, { date: new Date(Date.now() - 2 * 864e5).toISOString().slice(0, 10), time: '07:30', level: 41, met: false }] } };
  st['sensor.cjp_demo_last_full_charge'] = { entity_id: 'sensor.cjp_demo_last_full_charge', state: new Date(Date.now() - 50 * 36e5).toISOString(), attributes: {} };
  const cj = mk({ type: 'custom:em-chart-card', analysis: true, header: { show: true, title: 'CJP' }, graph_span: '96h', series: [{ entity: 'sensor.cjp_demo_analysis', data_generator: 'return [[Date.now() - 80 * 36e5, 1], [Date.now(), 3]];' }] });
  await cj.el._regen();
  console.log('CJP pins:', [...strip(cj.el.shadowRoot.innerHTML).matchAll(/class="evt"[\s\S]*?(?:<text[^>]*>([^<]*)<|<\/g>)/g)].map((m) => m[1] || '(no label)').join(', '));
})();
