// Checks the demo price chart: price axis bottom, sell price as dashed line, solar zero on the price zero line.
const fs = require('fs');
const vm = require('vm');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } dispatchEvent() {} get clientWidth() { return 900; } }
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
const run = async (label, cfg, states) => {
  const hass = { states, locale: { language: 'da' }, themes: { darkMode: true }, config: { currency: 'DKK' } };
  const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
  const html = el.shadowRoot.innerHTML;
  const left = [...html.matchAll(/y="([\d.]+)" class="ax" text-anchor="end">([^<]+)</g)].map((m) => `${m[2]}@${m[1]}`);
  const right = [...html.matchAll(/<text x="[\d.]+" y="([\d.]+)" class="ax">([^<]+)</g)].map((m) => `${m[2]}@${m[1]}`);
  const zeroLeft = (html.match(/y="([\d.]+)" class="ax" text-anchor="end">0</) || [])[1];
  console.log(`${label}: left=${left.join(' | ')} | right=${right.join(' | ')}`);
  console.log(`   left 0 label y=${zeroLeft} | right 0 label y=${(right.find((r) => r.startsWith('0@')) || '').split('@')[1]} | dashed sell line=${/stroke-dasharray="5 4"/.test(html)} | NaN=${/NaN/.test(html)}`);
};
(async () => {
  const view = E.demoView();
  const price = view.sections.flatMap((s) => s.cards).find((c) => c.card && /Elpris/.test((c.card.header || {}).title || '')).card;
  await run('demo price chart', price, E.demoStates('solar'));
  // the real BattMind price chart (template, with the planner's price_chart and Solcast data)
  const H = 36e5, d0 = new Date(); d0.setHours(0, 0, 0, 0);
  const iso = (t) => new Date(t).toISOString();
  const pc = Array.from({ length: 672 }, (_, i) => ({ time: iso(d0.getTime() + i * 9e5), buy: 2 + Math.sin(i / 12) * 1.6, sell: 1 + Math.sin(i / 12), forecast: i > 250 }));
  const states = { 'sensor.battmind_powerwall_action': { entity_id: 'sensor.battmind_powerwall_action', state: 'x', attributes: { price_chart: pc, charge_timestamps: [], force_discharge_timestamps: [] } }, 'sensor.price_chart_provider': { state: 'ok', attributes: {} } };
  ['today', 'tomorrow'].forEach((k, day) => { states[`sensor.solcast_pv_forecast_forecast_${k}`] = { state: '1', attributes: { detailedHourly: Array.from({ length: 24 }, (_, hr) => ({ period_start: iso(d0.getTime() + (day * 24 + hr) * H), pv_estimate: Math.max(0, 4 * Math.sin(((hr - 6) / 12) * Math.PI)) })) } }; });
  const item = JSON.parse(fs.readFileSync(cardsFile, 'utf8'))[0];
  const cfg = E.resolveTemplates(item.card, E.evalVariables(item.wrapper.variables, { states, user: {} }), { states, user: {} });
  await run('real price chart', cfg, states);
})();
