// Solar charging on the battery plan curve: the real BattMind template chart and the demo plan, with the demo states.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
const el = (extra) => Object.assign({ innerHTML: '', style: {}, offsetWidth: 160, setAttribute() {}, listeners: {}, addEventListener(t, f) { this.listeners[t] = f; }, getBoundingClientRect: () => ({ left: 0, width: 600 }), querySelector: () => null }, extra);
class HTMLElement {
  attachShadow() { const nodes = { '.plot': el(), '.tip': el(), '#cur': el(), '#dots': el() }; this.shadowRoot = { innerHTML: '', querySelector: (s) => nodes[s] || null, querySelectorAll: () => [], addEventListener() {}, nodes }; return this.shadowRoot; }
  dispatchEvent() {}
  get clientWidth() { return 632; }
}
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0 };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
if (PREFIX === 'cjp') { console.log('skipped: BattMind-only checks (solar charging, gauge sky, calendar, savings tiles)'); process.exit(0); }
const E = helperOf(ctx);
const demo = E.demoStates('solar');
const states = Object.assign({}, demo, { 'sensor.battmind_powerwall_action': Object.assign({}, demo['sensor.battmind_demo_powerwall_action'], { entity_id: 'sensor.battmind_powerwall_action' }) });
const hass = { states, locale: { language: 'da' }, themes: { darkMode: true }, config: { currency: 'DKK' } };
const check = async (label, cfg) => {
  const c = new defined[tag('chart-card')](); c.setConfig(cfg); c.hass = hass; await c._regen();
  const html = c.shadowRoot.innerHTML;
  const ranges = [...html.matchAll(/<clipPath id="solclip">(.*?)<\/clipPath>/g)].map((m) => (m[1].match(/<rect/g) || []).length)[0] || 0;
  console.log(`${label}: solar ranges=${ranges} | yellow curve=${/clip-path="url\(#solclip\)" fill="none" style="stroke:#f5c518"/.test(html)} | tint=${/fill:url\(#solg\)/.test(html)} | legend chip=${/class="lgx".*Solopladning/.test(html)} | sun sparks=${(html.match(/fill:(#ffd36a|#f5c518);--rise/g) || []).length} | NaN=${/NaN/.test(html)}`);
  // tooltip over a solar hour
  const n = c.shadowRoot.nodes; let found = '';
  for (let x = 0; x <= 600 && !found; x += 3) { n['.tip'].innerHTML = ''; n['.plot'].listeners.pointermove({ clientX: x }); if (/Solopladning/.test(n['.tip'].innerHTML)) found = htmlText(n['.tip'].innerHTML.replace(/<div class="r">/g, ' | ')).replace(/\s+/g, ' ').trim(); }
  console.log('   tooltip in a solar hour:', found || '(none)');
  const off = new defined[tag('chart-card')](); off.setConfig(Object.assign({}, cfg, { effects: false })); off.hass = hass; await off._regen();
  console.log('   with effects: false → yellow curve still shown:', /stroke:#f5c518/.test(off.shadowRoot.innerHTML), '| sparks:', /--rise/.test(off.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '')));
};
(async () => {
  const tpl = JSON.parse(fs.readFileSync(cardsFile, 'utf8'))[1].card;
  await check('BattMind template SoC chart', Object.assign({}, tpl, { graph_span: '48h', brush: { selection_span: '48h' } }));
  const plan = E.demoView().sections.flatMap((s) => s.cards).find((x) => x.card && /^Plan/.test((x.card.header || {}).title || '')).card;
  await check('demo plan chart', plan);
})();
