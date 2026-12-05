// For every demo card: each effect that shows with all effects on must disappear when only that effect is switched off.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
  get clientWidth() { return 420; }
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
const E = helperOf(ctx);
const marker = {
  intro: /class="[^"]*sweep|class="reveal"/, stripe: /class="run/, low: /lowp|lowhalo|lowt/, full: /class="twk"/, sky: /class="rays"|class="star"/, aurora: /class="aur"/,
  flow: /class="flow"/, coins: /class="coins"/, icons: /r-home/, spotlight: /BILLIGST/, particles: /pfx bub/, rain: /pfx drop/,
  sunsparks: /fill:#ffd36a/, nowbar: /nowbar/, planglow: /stroke-width="[\d.]+" opacity="\.35" filter="url\(#glw\)"/, nowdot: /class="ping"/,
  countdown: /class="ants"/, road: /class="road"/, best: /class="twk"/, confetti: /class="cft"/, payback: /class="ping"/, legendpulse: /i class="on"/, livedot: /class="ping"/, peaks: /class="pk"/, avgline: /class="avg"/, nowcol: /class="nowcol"/, zerofill: /class="zf"/, fan: /class="fan"/, youhere: /class="you"/, ghost: /class="ghost"/, kpitiles: /class="kpt"/, heatmap: /class="hm"/, trend: /class="trend"/, projection: /class="proj"/, shade: /class="shade"/, events: /class="evt"/,
};
const render = async (card, off) => {
  const states = E.demoStates(card.scenario);
  const hass = { states, locale: { language: 'da' }, themes: { darkMode: true }, config: { currency: 'DKK' }, callWS: async (m) => E.demoHistory(m) };
  const el = new defined[card.card.type.replace('custom:', '')]();
  el.setConfig(Object.assign({}, card.card, { effects_off: off })); el.hass = hass; if (el._regen) await el._regen();
  return el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
};
(async () => {
  let bad = 0;
  const seen = new Set();
  for (const card of E.demoView().sections.flatMap((s) => s.cards).filter((c) => c.type === `custom:${PREFIX}-demo-card`)) {
    const name = `${(card.card.header || {}).title || 'Status'} [${card.scenario}]`;
    const on = await render(card, []);
    const present = Object.keys(marker).filter((k) => marker[k].test(on));
    const results = [];
    for (const k of present) {
      // markers shared by several effects (ping, twk) are only checked where that effect is the one drawing them
      const offHtml = await render(card, [k]);
      const gone = !marker[k].test(offHtml);
      const shared = ['nowdot', 'payback', 'livedot', 'full', 'best', 'particles'].includes(k) && present.filter((x) => marker[x].source === marker[k].source).length > 1;
      if (!gone && !shared) bad++;
      if (gone) seen.add(k);
      results.push(`${k}:${gone ? 'off✓' : shared ? 'shared' : 'STILL ON'}`);
    }
    console.log(`${name.padEnd(48)} ${results.join(' ')}`);
  }
  const price = E.demoView().sections.flatMap((s) => s.cards).find((c) => c.card && /Elpris/.test((c.card.header || {}).title || ''));
  const none = await render(price, ['particles', 'rain', 'sunsparks']);
  console.log('price chart with particles, rain and sun sparks off — any particle left:', /class="pfx/.test(none));
  const allOffHtml = await render(price, ['intro', 'spotlight', 'particles', 'rain', 'sunsparks', 'nowbar']);
  console.log('price chart with all its effects off — reveal/spot/pfx/nowbar left:', /class="reveal"|BILLIGST|class="pfx|nowbar/.test(allOffHtml));
  console.log('effect keys switched off at least once:', [...seen].sort().join(', '));
  console.log('panel registered:', !!defined[tag('effects-panel')]);
  console.log(bad ? `PROBLEMS: ${bad}` : 'EVERY EFFECT SWITCHES OFF');
})();
