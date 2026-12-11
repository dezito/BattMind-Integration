// Checks that the status card takes the sensors the integration names (live) before guessing from names and units:
// live.soc picks the gauge, live.battery_power / home_power / solar_power give the roles (label and chip colour), also with
// power in mW; without live the card guesses (a Powerwall house or solar sensor would be taken for the battery).
// Under 100 W the battery only uses its own standby power: idle, not discharging, and no flow dots from it.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } dispatchEvent() {} }
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn() {}, error() {}, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const S = (id, state, attrs) => [id, { entity_id: id, state: String(state), attributes: attrs || {} }];
const render = (rows, live, width) => {
  const states = Object.fromEntries(rows.map((r) => S(...r)));
  const hass = { states, entities: {}, devices: {}, config: { currency: 'DKK' }, locale: { language: 'en' }, themes: { darkMode: false } };
  const el = new defined[tag('status-card')]();
  if (width) el.clientWidth = width;
  el.setConfig(Object.assign({ type: `custom:${tag('status-card')}`, insights: false, entities: rows.map((r) => ({ entity: r[0] })) }, live ? { live } : {}));
  el.hass = hass;
  const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
  const gauge = htmlText((html.match(/<svg[\s\S]*?<\/svg>/) || [''])[0]);
  const text = htmlText(html.replace(/<svg[\s\S]*?<\/svg>/g, ' ')).replace(/\s+/g, ' ');
  return { html, gauge, text };
};
const flow = (power, unit) => [
  ['sensor.ess_storage', 55, { unit_of_measurement: '%', friendly_name: 'ESS storage' }],
  ['sensor.ess_flow', power, { unit_of_measurement: unit, friendly_name: 'ESS flow' }],
  ['sensor.house_load', 600, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'House load' }],
];
const battery = { soc: 'sensor.ess_storage', battery_power: 'sensor.ess_flow' };
const role = (r) => /\b(Charging|Discharging)\b/.test(r.text);
// with the sun as a source: the flow paths drawn (sun → house, and sun → battery only while it really charges)
const sunPaths = (w) => { const r = render([...flow(w, 'W'), ['sensor.pv', 1000, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'PV' }]], Object.assign({ solar_power: 'sensor.pv', home_power: 'sensor.house_load' }, battery), 600); return ((r.html.match(/<svg class="flow"[\s\S]*?<\/svg>/) || [''])[0].match(/<path /g) || []).length; };
// standby use (50 W) against real discharging (300 W) with the flow dots drawn (a wide card)
const standby = (w) => { const r = render(flow(w, 'W'), battery, 600); return { dis: /\bDischarging\b/.test(r.text), idle: /\bIdle\b/.test(r.gauge), dots: r.html.includes('fill:#22c55e') }; };
const green = (r) => r.html.includes('--c:#22c55e');
// live.soc wins over the guess: a phone battery (device_class battery) listed first is not the gauge
const gaugeRows = [['sensor.phone_battery', 15, { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'Phone' }], ...flow(-800, 'W')];
// a Powerwall: house and solar sensors named after the Powerwall, told apart only by live
const pw = [
  ['sensor.powerwall_charge', 55, { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'PW charge' }],
  ['sensor.powerwall_battery_now', -900, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'PW battery' }],
  ['sensor.powerwall_load_now', 700, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'PW site A' }],
  ['sensor.powerwall_solar_now', 1600, { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'PW site B' }],
];
const pwLive = { soc: 'sensor.powerwall_charge', battery_power: 'sensor.powerwall_battery_now', home_power: 'sensor.powerwall_load_now', solar_power: 'sensor.powerwall_solar_now' };
const pwRoles = (r) => /\bHome\b/.test(r.text) && /\bSolar\b/.test(r.text);
const cases = [
  ['live names the battery power (W): role and green chip', (() => { const r = render(flow(-800, 'W'), battery); return role(r) && green(r); })(), true],
  ['live names the battery power (mW)', role(render(flow(-800000, 'mW'), battery)), true],
  ['without live, the name says nothing: no battery role, no battery colour', (() => { const r = render(flow(-800, 'W'), null); return role(r) || green(r); })(), false],
  ['live.soc picks the gauge (55 %, not the phone\'s 15 %)', /\b55\b/.test(render(gaugeRows, battery).gauge), true],
  ['without live.soc the guess takes the phone', /\b15\b/.test(render(gaugeRows, null).gauge), true],
  ['Powerwall house and solar told apart by live', pwRoles(render(pw, pwLive)), true],
  ['Powerwall without live: house and solar guessed as battery', pwRoles(render(pw, null)), false],
  ['standby 50 W: idle, not discharging, no flow from the battery', JSON.stringify(standby(50)), JSON.stringify({ dis: false, idle: true, dots: false })],
  ['standby -50 W the other way: idle too', JSON.stringify(standby(-50)), JSON.stringify({ dis: false, idle: true, dots: false })],
  ['100 W is no longer standby: discharging with flow dots', JSON.stringify(standby(100)), JSON.stringify({ dis: true, idle: false, dots: true })],
  ['standby -50 W with the sun: one flow (sun → house), none into the battery', sunPaths(-50), 1],
  ['charging 400 W from the sun: a flow into the battery too', sunPaths(-400), 2],
  ['300 W: discharging with flow dots from the battery', JSON.stringify(standby(300)), JSON.stringify({ dis: true, idle: false, dots: true })],
];
let bad = 0;
for (const [name, got, want] of cases) { if (got !== want) bad++; console.log(`${name}: ${got} (expected ${want})`); }
console.log(bad ? `FAIL: ${bad} status roles` : 'status card live sensors OK');
