// The preset engine and the visual editor: a chart card with `preset` builds its own series (from the integration's presets) and has a form
// for Home Assistant's visual editor; the other cards have forms too. A test preset is registered, so this does not depend on the presets
// an integration ships (those have their own test).
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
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
const DOMAIN = { battmind: 'battmind', cjp: 'cable_juice_planner' }[PREFIX] || PREFIX;

let bad = 0;
const check = (name, ok, extra) => { console.log(`${ok ? 'ok     ' : 'FAILED '}${name}${ok ? '' : ` ${extra === undefined ? '' : JSON.stringify(extra)}`}`); if (!ok) bad++; };
const throws = (fn) => { try { fn(); return false; } catch (e) { return e.message || true; } };

// a test preset: reads the sensor ending in _engine_probe
api.presets.engine_probe = {
  entity: 'engine_probe',
  options: [{ name: 'show_x', selector: { boolean: {} } }],
  build: (o, t, ctx2) => ({
    header: { show: true, title: t.form_preset }, graph_span: '24h', apex_config: { chart: { height: 200 } },
    series: [
      { entity: o.entity, name: `${ctx2.lang}:${o.show_x ? 'x' : 'plain'}`, type: 'column', data_generator: 'return [];' },
      { entity: ctx2.sib('analysis'), name: 'sibling', data_generator: 'return [];' },
      // written with the default base of the integration, like the presets are
      { entity: `sensor.${PREFIX}_other`, name: 'default name', data_generator: `return hass.states['sensor.${PREFIX}_other'] ? [] : [];` },
    ],
  }),
};
const ID = 'sensor.engine_engine_probe';
const hassFor = (lang, withEntity = true) => ({
  states: withEntity ? { [ID]: { entity_id: ID, state: 'ok', attributes: {} } } : {}, entities: withEntity ? { [ID]: { platform: DOMAIN } } : {},
  locale: { language: lang }, themes: { darkMode: false },
});
const make = (cfg, hass) => { const card = new defined[tag('chart-card')](); card.setConfig(cfg); if (hass) card.hass = hass; return card; };

(async () => {
  check('an unknown preset is refused', /unknown preset/.test(throws(() => make({ preset: 'nope' }))), throws(() => make({ preset: 'nope' })));

  // before hass: nothing to draw, but the card has a size
  let card = make({ preset: 'engine_probe' });
  check('a preset card has a size before hass', card.getCardSize() >= 3, card.getCardSize());

  // the sensor is found from the integration's entities when the config has none
  card = make({ preset: 'engine_probe', show_x: true, title: 'Mine', height: 320 }, hassFor('da'));
  const cfg = card._cfg;
  check('the preset is expanded with the sensor found', cfg && cfg.series[0].entity === ID, cfg && cfg.series);
  check('the language of Home Assistant is passed to the preset', cfg && cfg.series[0].name === 'da:x', cfg && cfg.series[0].name);
  check('a sibling sensor comes from the base of the chosen sensor', cfg.series[1].entity === 'sensor.engine_analysis', cfg.series[1].entity);
  check('the default names of the preset follow the base, also inside code', cfg.series[2].entity === 'sensor.engine_other' && cfg.series[2].data_generator.includes("states['sensor.engine_other']"), cfg.series[2]);
  check('title and height of the card config win', cfg.header.title === 'Mine' && cfg.apex.chart.height === 320, cfg.header);
  check('the preset keys are not left in the chart config', cfg.preset === undefined && cfg.show_x === undefined && cfg.entity === undefined);

  // a second entry (instance, car): its chart reads its own sensors, and a sensor of another kind is refused
  const ID2 = 'sensor.second_engine_probe';
  const two = hassFor('en'); two.states[ID2] = { entity_id: ID2, state: 'ok', attributes: {} }; two.entities[ID2] = { platform: DOMAIN };
  card = make({ preset: 'engine_probe', entity: ID2 }, two);
  check('the second entry reads its own sensors', card._cfg.series[0].entity === ID2 && card._cfg.series[1].entity === 'sensor.second_analysis' && card._cfg.series[2].entity === 'sensor.second_other', card._cfg && card._cfg.series.map((x) => x.entity));
  card = make({ preset: 'engine_probe', entity: 'sensor.engine_other' }, two);
  check('a sensor of another kind is refused', card._cfg === null && card.shadowRoot.innerHTML.includes('does not fit'), card.shadowRoot.innerHTML.slice(0, 160));
  card = make({ preset: 'engine_probe', entity: 'light.engine_engine_probe' }, two);
  check('an entity of another domain is refused', card._cfg === null && card.shadowRoot.innerHTML.includes('does not fit'));

  // own keys win over the preset; on / off / automatic become true / false / unset
  card = make({ preset: 'engine_probe', entity: ID, graph_span: '7d', detail: 'on', zoom: 'off', effects: 'auto', stacked: true }, hassFor('en'));
  check('a key of the card overrides the preset', card._cfg.graph_span === '7d' && card._cfg.stacked === true, card._cfg.graph_span);
  check('on / off / automatic', card._cfg.detail === true && card._cfg.zoom === false && card._cfg.effects === undefined, { d: card._cfg.detail, z: card._cfg.zoom, e: card._cfg.effects });

  // with no sensor the card says what to do, in the language of Home Assistant
  card = make({ preset: 'engine_probe' }, hassFor('da', false));
  check('no sensor: the card says so', card.shadowRoot.innerHTML.includes('Vælg en sensor') && card._cfg === null, card.shadowRoot.innerHTML.slice(0, 200));
  // and recovers when the sensor appears
  card.hass = hassFor('da');
  check('the card is built when the sensor appears', card._err === null && card._cfg && card._cfg.series[0].entity === ID, card._err);

  // the card picker's stub config points at a preset and the sensor
  const stub = defined[tag('chart-card')].getStubConfig(hassFor('en'));
  check('the stub config is a preset with the sensor', stub.preset && stub.entity !== undefined && !stub.series, stub);
  const stubNone = defined[tag('chart-card')].getStubConfig(hassFor('en', false));
  check('the stub config without a sensor is still a preset', !!stubNone.preset && stubNone.entity === undefined, stubNone);

  // a chart built again (its plan changed) keeps what the user did to it: hidden series, zoom, the picked column
  let rev = 1;
  api.presets.engine_rev = {
    entity: 'engine_probe',
    build: (o) => ({
      graph_span: rev >= 5 ? '14d' : '7d', apex_config: { chart: { height: 200 } },
      series: [
        { entity: o.entity, name: rev >= 4 ? 'renamed' : 'one', type: 'column', data_generator: `return []; // rev ${rev}` },
        { entity: o.entity, name: 'two', type: 'column', data_generator: 'return [];' },
        ...(rev >= 3 ? [{ entity: o.entity, name: 'three', type: 'column', data_generator: 'return [];' }] : []),
      ],
    }),
  };
  card = make({ preset: 'engine_rev', entity: ID }, hassFor('en'));
  card._watch = [ID];   // the generated presets name the sensors they follow; this hand-written one is told to
  card._hidden.add(1); card._zoom = 6 * 3600000; card._pan = 3600000; card._sel = Date.now();
  const keptSel = card._sel;
  rev = 2;
  const changed = hassFor('en'); changed.states[ID] = { entity_id: ID, state: 'changed', attributes: {} };
  card.hass = changed;
  check('the chart is built again when its sensor changes', card._cfg.series[0].data_generator.endsWith('rev 2'), card._cfg.series[0].data_generator);
  check('a rebuilt chart keeps the hidden series, the zoom and the pan', card._hidden.has(1) && card._zoom === 6 * 3600000 && card._pan === 3600000, { h: [...card._hidden], z: card._zoom, p: card._pan });
  check('a rebuilt chart keeps the picked column', card._sel === keptSel, card._sel);
  // a chart with another number of series starts over: the old indexes mean nothing
  rev = 3; card._watch = [ID];   // a hand-written preset names no sensors of its own, so it is told again
  const changed2 = hassFor('en'); changed2.states[ID] = { entity_id: ID, state: 'changed again', attributes: {} };
  card.hass = changed2;
  check('a rebuilt chart with other series starts over', card._cfg.series.length === 3 && !card._hidden.has(1) && card._pan === 0 && card._zoom === null && card._sel === null, { n: card._cfg.series.length, h: [...card._hidden], p: card._pan });

  card._hidden.add(1); card._pan = 7200000;
  rev = 4; card._watch = [ID];
  const changed3 = hassFor('en'); changed3.states[ID] = { entity_id: ID, state: 'changed a third time', attributes: {} };
  card.hass = changed3;
  check('a rebuilt chart with a renamed series starts over', card._cfg.series[0].name === 'renamed' && !card._hidden.has(1) && card._pan === 0, { h: [...card._hidden], p: card._pan });
  // the same series over another period: a zoom of the old period means nothing
  card._hidden.add(1); card._zoom = 6 * 3600000; card._pan = 3600000;
  rev = 5; card._watch = [ID];
  const changed4 = hassFor('en'); changed4.states[ID] = { entity_id: ID, state: 'a fourth time', attributes: {} };
  card.hass = changed4;
  check('a rebuilt chart with another period starts over', card._cfg.graph_span === '14d' && !card._hidden.has(1) && card._zoom === null && card._pan === 0, { s: card._cfg.graph_span, z: card._zoom, p: card._pan });

  // the form of the visual editor
  const form = await defined[tag('chart-card')].getConfigForm();
  const names = form.schema.map((s) => s.name);
  check('the chart form has the common fields and the preset option', ['preset', 'entity', 'title', 'graph_span', 'height', 'detail', 'zoom', 'effects', 'show_x'].every((n) => names.includes(n)), names);
  const sel = form.schema.find((s) => s.name === 'preset').selector.select.options;
  check('the form lists every preset', sel.some((o) => o.value === 'engine_probe') && sel.length === Object.keys(api.presets).length, sel.length);
  check('the form sensor is limited to the integration', form.schema.find((s) => s.name === 'entity').selector.entity.integration === DOMAIN);
  check('a chart with its own series is edited in YAML', /YAML/.test(throws(() => form.assertConfig({ series: [] }))) && throws(() => form.assertConfig({ preset: 'engine_probe' })) === false);
  check('labels in English', form.computeLabel({ name: 'graph_span' }) === 'Period' && form.computeHelper({ name: 'detail' }) === 'Automatic follows the chart.', form.computeLabel({ name: 'graph_span' }));
  ctx.navigator.language = 'da-DK';
  const formDa = await defined[tag('chart-card')].getConfigForm();
  check('labels in the language of the user', formDa.computeLabel({ name: 'graph_span' }) === 'Periode' && formDa.computeLabel({ name: 'detail' }).includes('søjle'), formDa.computeLabel({ name: 'graph_span' }));
  ctx.navigator.language = 'en';

  // the forms of the other cards
  const heading = await defined[tag('heading-card')].getConfigForm();
  check('heading form', heading.schema.map((s) => s.name).join() === 'heading,icon,heading_style');
  const md = await defined[tag('markdown-card')].getConfigForm();
  check('markdown form', md.schema[0].name === 'content' && md.schema[0].selector.text.multiline === true);
  const prog = await defined[tag('progress-card')].getConfigForm();
  check('progress form', prog.schema.map((s) => s.name).join() === 'entity,name');
  const status = await defined[tag('status-card')].getConfigForm();
  const sn = status.schema.map((s) => s.name);
  check('status form: sensors, live values and price unit', sn[0] === 'entities' && sn.includes('live') && sn.includes('price_unit'), sn);
  const live = status.schema.find((s) => s.name === 'live');
  check('the live values are sensors of their own', live.type === 'expandable' && live.schema.length >= 2 && status.computeLabel({ name: live.schema[0].name }).length > 0, live.schema.map((s) => s.name));
  check('a status card with options per row is edited in YAML', /YAML/.test(throws(() => status.assertConfig({ entities: [{ entity: 'sensor.a', name: 'x' }] }))) && throws(() => status.assertConfig({ entities: ['sensor.a'] })) === false);
  const statusStub = defined[tag('status-card')].getStubConfig({ entities: {}, states: {} });
  check('the status stub config is a list of sensors', Array.isArray(statusStub.entities), statusStub);
  const cal = defined[tag('calendar-card')];
  if (cal) { const f = await cal.getConfigForm(); check('calendar form', f.schema[0].name === 'entity' && f.schema.length >= 3); }

  // the texts: every language has the same keys as English, and no form field is left without a label
  const langs = Object.keys(api.presetTxt);
  check('the form texts are in every language', ['da', 'en', 'de', 'pl', 'uk', 'nl', 'sv', 'nb', 'fr', 'fi', 'es', 'it'].every((l) => langs.includes(l)), langs);
  const en = Object.keys(api.presetTxt.en).sort().join();
  // a regional language (en-GB) holds only the texts that differ from its language
  const regional = langs.filter((l) => l.includes('-'));
  check('a regional language has no key English lacks', regional.every((l) => Object.keys(api.presetTxt[l]).every((k) => k in api.presetTxt.en)), regional);
  const diff = langs.filter((l) => l !== 'en' && !l.includes('-')).filter((l) => {
    const own = Object.keys(api.presetTxt[l]).sort();
    return own.join() !== en;
  });
  check('every language has the keys of English', diff.length === 0, diff.map((l) => ({ l, missing: Object.keys(api.presetTxt.en).filter((k) => !(k in api.presetTxt[l])), extra: Object.keys(api.presetTxt[l]).filter((k) => !(k in api.presetTxt.en)) })));
  for (const l of langs) {
    const empty = Object.entries(api.presetTxt[l]).filter(([, v]) => typeof v !== 'string' || !v.trim()).map(([k]) => k);
    check(`no empty text in ${l}`, empty.length === 0, empty);
  }

  console.log(bad ? `${bad} failed` : 'all checks passed');
  process.exitCode = bad ? 1 : 0;
})();
