// The phase-3 cards: heading, progress, the markdown wrapper (style injected into the inner ha-markdown, content kept
// when that fails) and history-graph style configs in the chart card.
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
  replaceChildren(...k) { this.children = k; }
}
const made = [];
const document = { createElement: (t) => { const e = { tag: t, attrs: {}, textContent: '', setAttribute(k, v) { this.attrs[k] = v; } }; made.push(e); return e; } };
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, document, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error: console.log }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {}, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
if (!defined[tag('heading-card')]) { console.log('skipped: no heading card in this file (mockup)'); process.exit(0); }
let bad = 0;
const check = (name, ok, extra) => { if (!ok) bad++; console.log(`${name.padEnd(58)} ${ok ? 'ok  ' : 'FAIL'}${extra ? ` ${extra}` : ''}`); };
const text = (h) => htmlText(h.replace(/<style>[\s\S]*?<\/style>/, '')).replace(/\s+/g, ' ').trim();
(async () => {
  // heading
  const hd = new defined[tag('heading-card')](); hd.setConfig({ heading: 'Analyse <b>', icon: 'mdi:chart-line' });
  check('heading: title with icon, text escaped', /class="hd title"/.test(hd.shadowRoot.innerHTML) && /mdi:chart-line/.test(hd.shadowRoot.innerHTML) && /Analyse &lt;b&gt;/.test(hd.shadowRoot.innerHTML));
  const sub = new defined[tag('heading-card')](); sub.setConfig({ heading: 'Del', heading_style: 'subtitle' });
  check('heading: subtitle style, no icon', /class="hd subtitle"/.test(sub.shadowRoot.innerHTML) && !/ha-icon/.test(sub.shadowRoot.innerHTML));
  let threw = false; try { new defined[tag('heading-card')]().setConfig({}); } catch (e) { threw = /heading missing/.test(e.message); }
  check('heading: a config without heading is refused', threw);
  // progress
  const st = (state, status) => ({ entity_id: 'sensor.p', state: String(state), attributes: { status, friendly_name: 'What-if' } });
  const hass = (s) => ({ states: { 'sensor.p': s }, locale: { language: 'da' } });
  const cfg = { entity: 'sensor.p', state_attribute: 'status', active_state: ['running', 'stopping'] };
  const pr = new defined[tag('progress-card')](); pr.setConfig(cfg); pr.hass = hass(st(42, 'running'));
  check('progress: running shows 42 % with the shimmer', /42 %/.test(text(pr.shadowRoot.innerHTML)) && /fill run" style="width:42%"/.test(pr.shadowRoot.innerHTML), text(pr.shadowRoot.innerHTML));
  pr.hass = hass(st(100, 'idle'));
  check('progress: idle shows the status, an empty bar', /idle/.test(text(pr.shadowRoot.innerHTML)) && /style="width:0%"/.test(pr.shadowRoot.innerHTML) && !/ run"/.test(pr.shadowRoot.innerHTML), text(pr.shadowRoot.innerHTML));
  const pr2 = new defined[tag('progress-card')](); pr2.setConfig(Object.assign({ effects: false }, cfg)); pr2.hass = hass(st(10, 'running'));
  check('progress: effects off, no shimmer', !/ run"/.test(pr2.shadowRoot.innerHTML));
  const pr3 = new defined[tag('progress-card')](); pr3.setConfig({ entity: 'sensor.none' }); pr3.hass = { states: {}, locale: { language: 'da' } };
  check('progress: a missing entity shows –', /–/.test(text(pr3.shadowRoot.innerHTML)));
  // markdown wrapper: the inner card is Home Assistant's; the style goes into its ha-markdown
  const md = { shadowRoot: { kids: [], querySelector(q) { return q === 'style[data-cards]' ? this.kids[0] || null : null; }, appendChild(k) { this.kids.push(k); } } };
  const inner = { style: { props: {}, setProperty(k, v) { this.props[k] = v; } }, shadowRoot: { querySelector: (q) => (q === 'ha-markdown' ? md : null) }, getCardSize: () => 4, getGridOptions: () => ({ columns: 6 }) };
  let created = null;
  ctx.loadCardHelpers = async () => ({ createCardElement: (c) => { created = c; return inner; } });
  const mk = new defined[tag('markdown-card')](); mk.setConfig({ content: '{{ states("sensor.x") }}', sections: true, text_only: true });
  mk.hass = { states: {} };
  await mk._making; await new Promise((r) => setTimeout(r, 30));
  check('markdown: the inner card is a markdown card, options kept', created && created.type === 'markdown' && created.text_only === true && created.sections === undefined && created.content.includes('{{'));
  check('markdown: table border variable set on the inner card', inner.style.props['--markdown-table-border-color'] === 'transparent');
  check('markdown: one style in ha-markdown, with the section rule', md.shadowRoot.kids.length === 1 && /h4\{margin-top:28px/.test(md.shadowRoot.kids[0].textContent) && /summary/.test(md.shadowRoot.kids[0].textContent));
  check('markdown: size and grid options come from the inner card', mk.getCardSize() === 4 && mk.getGridOptions().columns === 6);
  // the inner card never renders ha-markdown: no error, the card is still there
  const inner2 = { style: { setProperty() {} }, shadowRoot: { querySelector: () => null } };
  ctx.loadCardHelpers = async () => ({ createCardElement: () => inner2 });
  const mk2 = new defined[tag('markdown-card')](); mk2.setConfig({ content: 'x' }); await mk2._making;
  check('markdown: no ha-markdown yet is not an error', mk2.children && mk2.children[0] === inner2);
  mk2._el = null; // ends its style polling (the card stops it when its inner card changes), so the run doesn't wait for it
  // ha-markdown comes late (after the polling) or is rendered anew: the next hass update adds the style
  let shown = null;
  const mdOf = () => ({ shadowRoot: { kids: [], querySelector(q) { return q === 'style[data-cards]' ? this.kids[0] || null : null; }, appendChild(k) { this.kids.push(k); } } });
  const inner4 = { style: { setProperty() {} }, shadowRoot: { querySelector: (q) => (q === 'ha-markdown' ? shown : null) } };
  ctx.loadCardHelpers = async () => ({ createCardElement: () => inner4 });
  const mk4 = new defined[tag('markdown-card')](); mk4.setConfig({ content: 'x' }); await mk4._making;
  shown = mdOf(); mk4.hass = { states: {} };
  const late = shown.shadowRoot.kids.length === 1 && /nth-child\(odd\)/.test(shown.shadowRoot.kids[0].textContent);
  shown = mdOf(); mk4.hass = { states: {} };
  check('markdown: a late or new ha-markdown gets the style (zebra rows) on the next update', late && shown.shadowRoot.kids.length === 1);
  mk4.hass = { states: {} };
  check('markdown: the style is added once', shown.shadowRoot.kids.length === 1);
  mk4._el = null;
  ctx.loadCardHelpers = undefined;
  const mk3 = new defined[tag('markdown-card')](); mk3.setConfig({ content: 'x' }); await mk3._making;
  check('markdown: without card helpers nothing breaks', true);
  // chart card with a history-graph style config
  const ch = new defined[tag('chart-card')]();
  ch.setConfig({ entities: ['sensor.soc', { entity: 'sensor.pw', name: 'Effekt' }], hours_to_show: 48, analysis: true, title: 'Historik' });
  check('chart: a history config waits for hass', !ch._cfg);
  ch._regen = async () => {};
  ch.hass = { states: { 'sensor.soc': { entity_id: 'sensor.soc', state: '50', attributes: { unit_of_measurement: '%', friendly_name: 'SoC' } }, 'sensor.pw': { entity_id: 'sensor.pw', state: '1', attributes: { unit_of_measurement: 'W' } } }, locale: { language: 'da' } };
  const c = ch._cfg || {};
  check('chart: history series, two axes, 48 h, analysis kept', (c.series || []).length === 2 && c.series.every((s) => s.history) && c.graph_span === '48h' && c.analysis === true && (c.yaxis || []).length === 2 && c.series[1].name === 'Effekt', JSON.stringify({ n: (c.series || []).length, span: c.graph_span, analysis: c.analysis }));
  console.log(bad ? `FAILED: ${bad}` : 'ALL PHASE-3 CARD CHECKS OK');
})();
