// The card picker's suggestion for an entity (getEntitySuggestion on window.customCards, Home Assistant 2026.6+): the chart
// and status cards are suggested for this integration's own sensors only (entity registry platform), and the suggested
// config is one the card accepts. The other registered cards have no suggestion.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, setTimeout, clearTimeout, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const SPEC = vm.runInContext('SPEC', ctx);
const P = SPEC.prefix, DOMAIN = SPEC.domain;
const results = [];
const check = (name, ok, detail = '') => { results.push(ok); console.log(`${name.padEnd(66)} ${ok ? 'ok  ' : 'FAIL'}${ok ? '' : `  ${detail}`}`); };

const card = (type) => ctx.customCards.find((c) => c.type === type);
const chart = card(`${P}-chart-card`), status = card(`${P}-status-card`);
const OWN = { platform: DOMAIN }, OTHER = { platform: 'template' };
const hass = {
  states: {
    'sensor.own_power': { entity_id: 'sensor.own_power', state: '1200', attributes: { unit_of_measurement: 'W', device_class: 'power' } },
    'sensor.own_battery_level': { entity_id: 'sensor.own_battery_level', state: '56', attributes: { unit_of_measurement: '%', device_class: 'battery' } },
    'sensor.own_energy': { entity_id: 'sensor.own_energy', state: '4.2', attributes: { unit_of_measurement: 'kWh' } },
    'sensor.own_unavailable_price': { entity_id: 'sensor.own_unavailable_price', state: 'unavailable', attributes: { unit_of_measurement: 'kr/kWh' } },
    'sensor.own_text': { entity_id: 'sensor.own_text', state: 'Charging', attributes: {} },
    'switch.own_switch': { entity_id: 'switch.own_switch', state: 'on', attributes: {} },
    'sensor.other_power': { entity_id: 'sensor.other_power', state: '900', attributes: { unit_of_measurement: 'W', device_class: 'power' } },
    'sensor.unregistered_power': { entity_id: 'sensor.unregistered_power', state: '900', attributes: { unit_of_measurement: 'W' } },
  },
  entities: {
    'sensor.own_power': OWN, 'sensor.own_battery_level': OWN, 'sensor.own_energy': OWN, 'sensor.own_unavailable_price': OWN,
    'sensor.own_text': OWN, 'switch.own_switch': OWN, 'sensor.other_power': OTHER,
  },
};
const suggest = (entry, id, h = hass) => entry.getEntitySuggestion(h, id);

check('the chart and status cards offer a suggestion', typeof chart.getEntitySuggestion === 'function' && typeof status.getEntitySuggestion === 'function');
check('the other cards offer none', ctx.customCards.filter((c) => c !== chart && c !== status).every((c) => c.getEntitySuggestion === undefined));
check('every card keeps its name and description', ctx.customCards.every((c) => c.name && c.description));

// chart: a number of the integration's own sensors, with its history
const s = suggest(chart, 'sensor.own_energy');
check('chart: an own number gets the chart with its history',
  s && s.config.type === `custom:${P}-chart-card` && s.config.series.length === 1 && s.config.series[0].entity === 'sensor.own_energy' && s.config.series[0].history === true,
  JSON.stringify(s));
check('chart: an own sensor with a unit, unavailable now, still gets it', !!suggest(chart, 'sensor.own_unavailable_price'));
for (const id of ['sensor.own_text', 'switch.own_switch', 'sensor.other_power', 'sensor.unregistered_power', 'sensor.missing']) {
  check(`chart: no suggestion for ${id}`, suggest(chart, id) === null, JSON.stringify(suggest(chart, id)));
}
check('chart: no suggestion without the registry', suggest(chart, 'sensor.own_power', { states: hass.states }) === null);
check('chart: no suggestion without hass', suggest(chart, 'sensor.own_power', null) === null);

// status: a battery level or a power of the integration's own sensors
for (const id of ['sensor.own_power', 'sensor.own_battery_level']) {
  const r = suggest(status, id);
  check(`status: ${id} gets the status card`, r && r.config.type === `custom:${P}-status-card` && JSON.stringify(r.config.entities) === JSON.stringify([id]), JSON.stringify(r));
}
for (const id of ['sensor.own_energy', 'sensor.own_text', 'sensor.other_power', 'sensor.unregistered_power']) {
  check(`status: no suggestion for ${id}`, suggest(status, id) === null, JSON.stringify(suggest(status, id)));
}

// the suggested configs are accepted by the cards
for (const [entry, id] of [[chart, 'sensor.own_energy'], [status, 'sensor.own_power']]) {
  const { config } = suggest(entry, id);
  let error = null;
  try { new defined[config.type.replace(/^custom:/, '')]().setConfig(config); } catch (e) { error = e; }
  check(`${config.type} accepts the suggested config`, error === null, String(error));
}

const failed = results.filter((ok) => !ok).length;
console.log(failed ? `${failed} FAIL` : `all ${results.length} ok`);
process.exit(failed ? 1 : 0);
