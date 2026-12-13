// A click on a column picks it: the other columns fade and a panel above the chart shows that column's values
// (a tile per series with the change from the month before, the stack total, and the figures of a series that is not drawn).
// A second click on the same column clears it. Analysis charts have it by default; detail: true / false overrides.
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
const ctx = { HTMLElement, CustomEvent: class {}, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: console.log, error: console.log, log: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;

let bad = 0;
const check = (name, ok, extra) => { console.log(`${ok ? 'ok     ' : 'FAILED '}${name}${ok ? '' : ` ${extra === undefined ? '' : JSON.stringify(extra)}`}`); if (!ok) bad++; };

// six months ending with the current one, first of the month at local midnight
const now = new Date();
const rows = [];
for (let i = 5; i >= 0; i--) {
  const t = new Date(now.getFullYear(), now.getMonth() - i, 1).getTime();
  rows.push({ t, grid: 100 + i * 10, solar: 40 + i * 5, cycles: 3 + i });
}
const gen = (k) => `return (entity.attributes.months || []).map(r => [r.t, r.${k}]);`;
const base = () => ({
  analysis: true, stacked: true, graph_span: '400d', span: { end: 'month' }, header: { show: true, title: 'Test' },
  apex_config: { chart: { height: 260 } },
  series: [
    { entity: 'sensor.x', name: 'Grid', type: 'column', color: '#2a8cff', unit: ' kWh', float_precision: 0, data_generator: gen('grid') },
    { entity: 'sensor.x', name: 'Solar', type: 'column', color: '#f5a524', unit: ' kWh', float_precision: 0, data_generator: gen('solar') },
    { entity: 'sensor.x', name: 'Cycles', type: 'column', color: '#22c55e', float_precision: 0, show: { in_chart: false }, data_generator: gen('cycles') },
  ],
});
const hassFor = (lang) => ({ states: { 'sensor.x': { entity_id: 'sensor.x', state: 'ok', attributes: { months: rows } } }, locale: { language: lang }, themes: { darkMode: true } });
const make = async (cfg, lang = 'da') => {
  const card = new defined[tag('chart-card')](); card._w = 632; card.setConfig(cfg); card.hass = hassFor(lang); await card._regen();
  return card;
};
const html = (card) => card.shadowRoot.innerHTML;
const count = (s, re) => (s.match(re) || []).length;
const click = (card, t, pointerType) => { const plot = card.shadowRoot.nodes['.plot']; plot.listeners.click({ clientX: plot._emK.X(t), pointerType }); };
// the class of each direct child of the ha-card, in order (the morphing render pairs children by position)
const children = (s) => {
  const inner = s.slice(s.indexOf('<ha-card'), s.lastIndexOf('</ha-card>'));
  const out = []; let depth = 0;
  for (const m of inner.slice(inner.indexOf('>') + 1).matchAll(/<(\/?)([a-zA-Z][\w-]*)([^>]*?)(\/?)>/g)) {
    if (m[4] || /^(br|hr|img|input)$/i.test(m[2])) { if (depth === 0) out.push((m[3].match(/class="([^"]*)"/) || [, m[2]])[1]); continue; }
    if (m[1]) depth--; else { if (depth === 0) out.push((m[3].match(/class="([^"]*)"/) || [, m[2]])[1]); depth++; }
  }
  return out;
};

(async () => {
  // analysis chart: the hint shows, nothing is picked, the plot is clickable
  let card = await make(base());
  check('hint under an analysis column chart', /class="hint">Tryk på en søjle/.test(html(card)));
  check('plot is marked clickable', /class="plot det"/.test(html(card)));
  check('no panel before a click', !/class="seld"/.test(html(card)));
  check('all columns at full strength before a click', count(html(card), /fill-opacity="0\.3"/g) === 0);

  // click the fourth month
  const pick = rows[3].t;
  click(card, pick);
  let h = html(card);
  check('the click picks the column', card._sel === pick, card._sel);
  check('the panel shows the picked month', /class="seld"/.test(h) && /class="selt">/.test(h));
  check('a tile per series, also the one that is not drawn', ['Grid', 'Solar', 'Cycles'].every((n) => h.includes(`<div class="n">${n}</div>`)));
  const total = rows[3].grid + rows[3].solar;
  check('the stack total is the sum of the drawn columns', h.includes(`<div class="n">I alt</div><div class="row"><b>${total} kWh</b>`), h.slice(h.indexOf('class="seld"'), h.indexOf('class="seld"') + 500));
  check('the change from the month before is shown', /▼|▲/.test(h) && h.includes('mod '));
  check('the other columns fade (two series, five other months)', count(h, /fill-opacity="0\.3"/g) === 10, count(h, /fill-opacity="0\.3"/g));
  check('the picked column stays at full strength', count(h, /fill-opacity="1"/g) === 2, count(h, /fill-opacity="1"/g));
  check('the clear hint replaces the pick hint', h.includes('Tryk igen for at se alle') && !h.includes('Tryk på en søjle'));

  // the same column again clears it
  click(card, pick);
  h = html(card);
  check('a second click clears the pick', card._sel === null && !/class="seld"/.test(h) && count(h, /fill-opacity="0\.3"/g) === 0);

  // a click left of the plot picks nothing
  card.shadowRoot.nodes['.plot'].listeners.click({ clientX: 2 });
  check('a click left of the plot picks nothing', card._sel === null, card._sel);

  // the plot keeps its place among the card's children whether or not a column is picked (the morphing render pairs by position)
  const before = children(html(card));
  click(card, pick);
  const during = children(html(card));
  check('the plot keeps its place in the card while a column is picked', before.indexOf(before.find((x) => /^plot/.test(x))) === during.indexOf(during.find((x) => /^plot/.test(x))) && before.some((x) => /^plot/.test(x)), { before, during });
  click(card, pick);

  // a weekday-style chart (own x formatter, stand-in dates) has no tiles: same stability, and no comparison with another date
  const xf = base(); xf.apex_config.xaxis = { labels: { formatter: 'EVAL:function(v){return "w" + v;}' } };
  const cx = await make(xf);
  const b2 = children(html(cx));
  click(cx, pick);
  const d2 = children(html(cx));
  check('same on a chart with an x formatter of its own', /^plot/.test(b2[b2.findIndex((x) => /^plot/.test(x))]) && b2.findIndex((x) => /^plot/.test(x)) === d2.findIndex((x) => /^plot/.test(x)), { b2, d2 });
  check('a chart with an x formatter shows no change from another date', /class="seld"/.test(html(cx)) && !/▼|▲/.test(html(cx)) && !html(cx).includes('mod '));

  // the month that is still running says so instead of a change
  click(card, rows[5].t);
  check('the running month says so, not a change', html(card).includes('i gang') && !/▼|▲/.test(html(card).slice(html(card).indexOf('class="seld"'), html(card).indexOf('class="plot'))), card._sel);
  click(card, rows[5].t);

  // a series hidden in the legend is left out of the panel
  click(card, pick); card._hidden.add(0); card._draw();
  check('a hidden series is left out of the panel', !html(card).includes('<div class="n">Grid</div>') && html(card).includes('<div class="n">Solar</div>'));
  card._hidden.delete(0); click(card, pick);

  // a pick that left the view is dropped
  card._sel = rows[0].t - 800 * 86400000; card._draw();
  check('a pick outside the view is dropped', card._sel === null && !/class="seld"/.test(html(card)));

  // a touch ends its hover and the shared cursor after the click (no pointerleave follows)
  click(card, pick, 'touch');
  check('a tap leaves no hover behind', card._hover === false, card._hover);
  click(card, pick, 'touch');

  // a picked month that is no longer in the data is not shown
  click(card, pick);
  card._sel = pick - 1; card._draw();
  check('a stale pick is ignored', !/class="seld"/.test(html(card)) && count(html(card), /fill-opacity="0\.3"/g) === 0);

  // the pick survives a data refresh and is dropped by a new config
  card._sel = pick; card.hass = hassFor('da'); await card._regen();
  check('the pick survives a refresh', card._sel === pick && /class="seld"/.test(html(card)));
  card.setConfig(base());
  check('a new config clears the pick', card._sel === null);

  // other languages
  card = await make(base(), 'en');
  check('English hint', html(card).includes('Tap a bar to see its details'));
  click(card, pick);
  check('English total and clear hint', html(card).includes('<div class="n">Total</div>') && html(card).includes('Tap again to show all'));
  card = await make(base(), 'de');
  check('German hint', html(card).includes('Für Details auf eine Säule tippen'));
  card = await make(base(), 'pl');
  check('Polish hint', html(card).includes('Dotknij słupka'));
  card = await make(base(), 'uk');
  check('Ukrainian hint', html(card).includes('Торкніться стовпця'));
  card = await make(base(), 'en-GB');
  check('en-GB falls back to the English hint', html(card).includes('Tap a bar to see its details'));

  // no series with a name: nothing to list, so no hint and no click (the columns would only fade)
  const nameless = base(); nameless.series.forEach((s) => { s.name = ''; });
  card = await make(nameless);
  check('without named series there is no detail', !/class="hint"/.test(html(card)) && !/class="plot det"/.test(html(card)));

  // detail: false turns it off, also on an analysis chart; a chart that is not analysis has none unless detail: true
  card = await make(Object.assign(base(), { detail: false }));
  check('detail: false has no hint and no click', !/class="hint"/.test(html(card)) && !/class="plot det"/.test(html(card)));
  const plain = base(); delete plain.analysis;
  card = await make(plain);
  check('a chart without analysis has no detail by default', !/class="hint"/.test(html(card)) && !/class="plot det"/.test(html(card)));
  card = await make(Object.assign(plain, { detail: true }));
  check('detail: true turns it on', /class="plot det"/.test(html(card)));
  click(card, pick);
  check('detail: true picks a column', card._sel === pick);

  // a line chart has no columns to pick
  const line = base(); line.series = line.series.map((s) => Object.assign({}, s, { type: 'line' })); line.stacked = false;
  card = await make(line);
  check('a line chart has no detail', !/class="hint"/.test(html(card)) && !/class="plot det"/.test(html(card)));

  console.log(bad ? `${bad} failed` : 'all checks passed');
  process.exitCode = bad ? 1 : 0;
})();
