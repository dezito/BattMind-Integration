// Checks the zoom labels, that the plan light pulse is gone, and the Danish pill texts through the real demo card.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {} replaceChildren(el) { this.child = el; }
  get clientWidth() { return 420; }
}
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0 };
ctx.window = ctx;
ctx.loadCardHelpers = async () => ({ createCardElement: (cfg) => { const el = new defined[cfg.type.replace('custom:', '')](); el.setConfig(cfg); return el; } });
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
(async () => {
  // zoom labels on the real price chart (7 days)
  const item = JSON.parse(fs.readFileSync(cardsFile, 'utf8'))[0];
  const states = { 'sensor.battmind_powerwall_action': { entity_id: 'sensor.battmind_powerwall_action', state: 'x', attributes: { price_chart: Array.from({ length: 672 }, (_, i) => { const d0 = new Date(); d0.setHours(0, 0, 0, 0); return { time: new Date(d0.getTime() + i * 9e5).toISOString(), buy: 2 + Math.sin(i / 12), sell: 1 }; }) } }, 'sensor.price_chart_provider': { state: 'ok', attributes: {} } };
  const cfg = E.resolveTemplates(item.card, E.evalVariables(item.wrapper.variables, { states, user: {} }), { states, user: {} });
  for (const lang of ['da', 'en', 'de']) {
    const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = { states, locale: { language: lang }, themes: {} }; await el._regen();
    console.log(`zoom (${lang}):`, [...el.shadowRoot.innerHTML.matchAll(/data-z="\d+" aria-pressed="\w+">([^<]+)</g)].map((m) => m[1]).join(' | '));
  }
  // demo tab through the real demo card: Danish pill text, no light pulse on the plan curve
  const view = E.demoView();
  const hass = { states: {}, locale: { language: 'da' }, themes: { darkMode: true }, config: { currency: 'DKK' }, formatEntityState: (st) => st.state };
  for (const card of view.sections.flatMap((s) => s.cards).filter((c) => c.type === `custom:${PREFIX}-demo-card`)) {
    const d = new defined[tag('demo-card')](); d.setConfig(card); d.hass = hass; await d._making; await d._update();
    const child = d.child; if (child._regen) await child._regen();
    const html = child.shadowRoot.innerHTML;
    const pill = (html.match(/class="pill"[^>]*><i><\/i><span>([^<]+)</) || [])[1];
    if (pill) console.log(`demo ${card.scenario.padEnd(5)} pill: ${pill}`);
    if (/class="shim"/.test(html)) console.log('LIGHT PULSE STILL PRESENT in', (card.card.header || {}).title);
  }
  console.log('done');
})();
