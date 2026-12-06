// Renders em-status-card with states shaped like the live BattMind / CJP status cards and prints what the user would see.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } dispatchEvent() {} }
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const S = (state, attrs) => ({ state: String(state), attributes: attrs || {} });
const states = {
  'sensor.batteries_state_of_capacity': S(62, { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'Batteries State of capacity' }),
  'sensor.battery_1_charge_discharge_power': S(-535, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Battery 1 Charge/Discharge power' }),
  'sensor.home_power_consumption': S(611, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Home power consumption' }),
  'sensor.inverter_input_power': S(117, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Inverter Input power' }),
  'sensor.battmind_kwh_charged_by_solar': S(89.464, { unit_of_measurement: 'kWh', device_class: 'energy', friendly_name: 'BattMind kWh ladet af sol' }),
  'sensor.stromligning_current_price_vat': S(2.67, { unit_of_measurement: 'kr/kWh', friendly_name: 'Strømligning Current price' }),
  'sensor.battmind_analysis': S(64.03, { unit_of_measurement: 'DKK', device_class: 'monetary', friendly_name: 'BattMind Besparelse denne måned', battery_size: 10 }),
  'sensor.battmind_current_charging_rule': S('Afladning tilladt\n☀️Aflader -399W⌛', { friendly_name: 'BattMind Nuværende lade regel' }),
  'sensor.battmind_powerwall_action': S('discharge_allowed', { device_class: 'enum', friendly_name: 'BattMind Powerwall handling' }),
  'sensor.mcqueen_battery_level': S(32, { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'McQueen Battery level' }),
  'number.cjp_tesla_battery_level': S(32, { unit_of_measurement: '%', friendly_name: 'Tesla Model 3 Batteriniveau' }),
  'sensor.cjp_tesla_charging_limit': S('unknown', { unit_of_measurement: '%', friendly_name: 'Tesla Model 3 Ladegrænse' }),
  'sensor.bil_lader_power': S(0, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Bil lader Power' }),
  'sensor.bil_lader_status': S('Disconnected', { friendly_name: 'Bil lader Status' }),
  'sensor.cjp_tesla_estimated_range': S(148, { unit_of_measurement: 'km', device_class: 'distance', friendly_name: 'Tesla Model 3 Estimeret rækkevidde' }),
  'sensor.cjp_tesla_kwh_cost_price': S(3.06, { unit_of_measurement: 'kr/kWh', friendly_name: 'Tesla Model 3 kWh kostpris' }),
  'sensor.cjp_tesla_current_charging_rule': S('Ladekabel frakoblet', { friendly_name: 'Tesla Model 3 Nuværende laderegel' }),
  'sensor.cjp_tesla_charger_action': S('stop', { device_class: 'enum', friendly_name: 'Tesla Model 3 Ladehandling' }),
};
const H = 36e5, h0 = Math.floor(Date.now() / H) * H;
const iso = (t, sep = 'T') => { const d = new Date(t), p = (n) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}${sep}${p(d.getHours())}:${p(d.getMinutes())}:00`; };
const price_chart = Array.from({ length: 200 }, (_, i) => ({ time: iso(h0 - 2 * H + i * 9e5), buy: 2.5 + Math.sin(i / 10), sell: 1.2, forecast: false }));
Object.assign(states['sensor.battmind_powerwall_action'].attributes, {
  price_chart, charge_timestamps: [16, 17, 18].map((i) => iso(h0 + i * H, ' ')), force_discharge_timestamps: [],
  battery_level_flow: Array.from({ length: 40 }, (_, i) => ({ hour: iso(h0 + i * H), battery_level: 40 + 60 * Math.max(0, Math.sin(i / 7)) })),
});
Object.assign(states['sensor.cjp_tesla_current_charging_rule'].attributes, {
  price_chart, charge_plan: [{ time: iso(h0 + 15 * H), end: `${iso(h0 + 15 * H + 380000)}.260870`, kwh: 1.16, price: 2.78 }, { time: iso(h0 + 16 * H), end: iso(h0 + 17 * H), kwh: 11, price: 2.5 }],
  distance_forecast: [{ time: iso(h0 + 20 * H + 6e5), end: iso(h0 + 30 * H), km: 95 }],
  battery_forecast: Array.from({ length: 120 }, (_, i) => ({ time: iso(h0 + i * 9e5), battery_level: 32 + i / 4 })),
});
states['sensor.battmind_battery_level_needed'] = S(77, { unit_of_measurement: '%', friendly_name: 'BattMind Behov til næste ladning' });
states['sensor.battmind_last_full_charge'] = S(new Date(Date.now() - 26 * H).toISOString(), { device_class: 'timestamp', friendly_name: 'BattMind Sidst fuldt opladet' });
states['sensor.cjp_tesla_last_full_charge'] = S(new Date(Date.now() - 2 * H).toISOString(), { device_class: 'timestamp', friendly_name: 'Tesla Model 3 Sidst fuldt opladet' });
states['sensor.cjp_tesla_analysis'] = S(93.3, { unit_of_measurement: '%', friendly_name: 'Tesla Model 3 Klar til afgang' });
for (const [k, v] of Object.entries(states)) v.entity_id = k;
const hass = { states, entities: { 'sensor.cjp_tesla_current_charging_rule': { device_id: 'd1' } }, devices: { d1: { name: 'Tesla Model 3' } }, config: { currency: 'DKK' }, locale: { language: 'da' }, themes: { darkMode: true } };
const show = (label, cfg) => {
  console.log(`== ${label}: isStatusCard=${helperOf(ctx).isStatusCard ? helperOf(ctx).isStatusCard(cfg) : '(mockup only)'}`);
  const el = new defined[tag('status-card')](); el.setConfig(cfg); el.hass = hass;
  const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
  const text = htmlText(html.replace(/<svg[\s\S]*?<\/svg>/g, (m) => ` [gauge: ${htmlText(m).replace(/\s+/g, ' ').trim()}] `)).replace(/\s+/g, ' ').trim();
  console.log(text);
  console.log('clickable:', (html.match(/data-k=/g) || []).length, '| bad:', /NaN|undefined|null/.test(html), '| sunny chip:', html.includes('class="chip sun"'), '| dark class:', html.includes(' dk"'));
};
const row = (e) => ({ entity: e, name: { type: 'entity' } });
show('BattMind status', { type: 'entities', entities: ['sensor.batteries_state_of_capacity', 'sensor.battery_1_charge_discharge_power', 'sensor.home_power_consumption', 'sensor.inverter_input_power', 'sensor.battmind_kwh_charged_by_solar', 'sensor.stromligning_current_price_vat', 'sensor.battmind_analysis'].map(row) });
show('CJP status', { type: 'entities', entities: ['sensor.mcqueen_battery_level', 'number.cjp_tesla_battery_level', 'sensor.cjp_tesla_charging_limit', 'sensor.bil_lader_power', 'sensor.bil_lader_status', 'sensor.cjp_tesla_estimated_range', 'sensor.cjp_tesla_kwh_cost_price'].map(row) });
(async () => {
  const cards = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
  for (const n of [1, 20, 0]) {
    let cfg = cards[n].card;
    if (n === 20) cfg = JSON.parse(JSON.stringify(cfg).replace(/sensor\.cjp_(?!tesla)/g, 'sensor.cjp_tesla_'));
    const el = new defined[tag('chart-card')](); el.setConfig(cfg); el.hass = hass; await el._regen();
    const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
    const kpi = [...html.matchAll(/<button class="kpi"[\s\S]*?<\/button>/g)].map((m) => htmlText(m[0]).replace(/\s+/g, ' ').trim());
    console.log(`chart #${n}: label=${(html.match(/class="lbl">([^<]*)/) || [])[1]} | glow=${html.includes('url(#glw)')} | now-dot=${html.includes('class="ping"')} | bad=${/NaN|undefined/.test(html)}`);
    console.log('   plan boxes:', kpi.join(' || ') || '(none)');
  }
})();
if (helperOf(ctx).isStatusCard) console.log('settings card is status?', helperOf(ctx).isStatusCard({ type: 'entities', entities: [row('switch.battmind_solar_charging'), row('number.battmind_min_sell_kwh')] }));
if (helperOf(ctx).isStatusCard) console.log('last full charge card is status?', helperOf(ctx).isStatusCard({ type: 'entities', entities: [row('number.battmind_full_charge_recommended'), row('sensor.battmind_last_full_charge')] }));
