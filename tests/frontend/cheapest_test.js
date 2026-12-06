// Checks the plan box "cheapest 3 hours": it is found among the real prices only; forecast prices (cheaper here) are never
// shown as the cheapest hours, and with only forecast prices ahead the box is left out.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } dispatchEvent() {} }
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn() {}, error() {}, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const S = (state, attrs) => ({ state: String(state), attributes: attrs || {} });
const H = 36e5, h0 = Math.floor(Date.now() / H) * H;
const iso = (t) => { const d = new Date(t), p = (n) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:00`; };
// real prices 3.00-3.09 until forecastFrom, then forecast prices of 1.00
const prices = (forecastFrom) => Array.from({ length: 200 }, (_, i) => {
  const t = h0 - 2 * H + i * 9e5, forecast = t >= forecastFrom;
  return { time: iso(t), buy: forecast ? 1 : 3 + (i % 10) / 100, sell: 1.2, forecast };
});
const boxes = async (price_chart) => {
  const states = {
    'sensor.battmind_powerwall_action': S('idle', { price_chart, charge_timestamps: [], force_discharge_timestamps: [], battery_level_flow: Array.from({ length: 40 }, (_, i) => ({ hour: iso(h0 + i * H), battery_level: 40 + 60 * Math.max(0, Math.sin(i / 7)) })) }),
    'sensor.cjp_tesla_current_charging_rule': S('x', { price_chart, charge_plan: [], distance_forecast: [], battery_forecast: [] }),
    'sensor.battmind_current_charging_rule': S('x', {}),
    'sensor.battmind_analysis': S(1, { battery_size: 10 }),
    'sensor.price_chart_provider': S('ok', {}),
  };
  for (const [k, v] of Object.entries(states)) v.entity_id = k;
  const hass = { states, entities: {}, devices: {}, config: { currency: 'DKK' }, locale: { language: 'da' }, themes: { darkMode: true } };
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  const found = [];
  for (const n of [1, 20, 0]) {
    let cfg = cards[n].card;
    if (n === 20) cfg = JSON.parse(JSON.stringify(cfg).replace(/sensor\.cjp_(?!tesla)/g, 'sensor.cjp_tesla_'));
    const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
    const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
    for (const m of html.matchAll(/<button class="kpi"[\s\S]*?<\/button>/g)) {
      const text = htmlText(m[0]).replace(/\s+/g, ' ').trim();
      if (/Billigste/.test(text)) found.push(text);
    }
  }
  return found;
};
(async () => {
  const mixed = await boxes(prices(h0 + 10 * H));
  const onlyForecast = await boxes(prices(h0 - 3 * H));
  console.log('real then forecast:', mixed.join(' || ') || '(none)');
  console.log('only forecast:', onlyForecast.join(' || ') || '(none)');
  const ok = mixed.length > 0 && mixed.every((t) => /3[,.]0\d/.test(t) && !/1[,.]00/.test(t)) && onlyForecast.length === 0;
  console.log(ok ? 'cheapest hours from real prices OK' : 'FAIL: cheapest hours');
})();
