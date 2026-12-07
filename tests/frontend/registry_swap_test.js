// Home Assistant frontends before 20261028 could run the cards before their scoped registry polyfill replaced
// window.customElements. The cards then define every element again in the new registry, for one minute at most.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const source = `'use strict';${fs.readFileSync(file, 'utf8')}`;
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
// a registry that refuses a name or a constructor it holds, and optionally one tag
const registry = (refuse) => {
  const defined = {};
  const classes = new Set();
  return {
    defined,
    get: (t) => defined[t],
    define: (t, c) => {
      if (refuse && t.endsWith(refuse)) throw new Error(`refused ${t}`);
      if (defined[t]) throw new Error(`${t} defined twice`);
      if (classes.has(c)) throw new Error(`a constructor used twice (${t})`);
      defined[t] = c;
      classes.add(c);
    },
  };
};
class HTMLElement { attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; } }
// the cards loaded into a fresh window; clock.skip moves Date.now() forward
const load = () => {
  const clock = { skip: 0 };
  class ClockDate extends Date { static now() { return Date.now() + clock.skip; } }
  const warns = [];
  const first = registry();
  const ctx = { HTMLElement, customElements: first, console: { info() {}, log() {}, warn: (...a) => warns.push(a.map(String).join(' ')), error: console.log }, Date: ClockDate, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(source, ctx);
  return { ctx, first, warns, clock };
};
const problems = [];

(async () => {
  // the registry is swapped: every element is defined again, then the check stops
  {
    const { ctx, first } = load();
    const tags = Object.keys(first.defined);
    if (!tags.some((t) => t.endsWith('-status-card'))) problems.push('no status card in the first registry');
    const second = registry();
    second.define('ha-own-element', class {});  // the polyfill's registry holds the app's own elements already
    ctx.customElements = second;  // the polyfill swaps window.customElements (ctx is the window)
    await wait(300);
    for (const t of tags) {
      if (!second.get(t)) problems.push(`${t} is not in the new registry`);
      else if (second.get(t) !== first.get(t)) problems.push(`${t}: the new registry got another constructor`);
    }
    if (Object.keys(first.defined).length !== tags.length) problems.push('the first registry changed');
    const strategy = tags.find((t) => t.startsWith('ll-strategy-view-'));
    if (!strategy || !second.get(strategy) || typeof second.get(strategy).generate !== 'function') problems.push('the view strategy has no generate in the new registry');
    const third = registry();
    ctx.customElements = third;
    await wait(300);
    if (Object.keys(third.defined).length) problems.push('the check went on after the first swap');
    console.log(`elements defined again: ${tags.length}`);
  }
  // one element is refused: the others are still defined, and the refusal is a warning
  {
    const { ctx, first, warns } = load();
    const tags = Object.keys(first.defined);
    const second = registry('-status-card');
    ctx.customElements = second;
    await wait(300);
    const missing = tags.filter((t) => !second.get(t));
    if (missing.length !== 1 || !missing[0].endsWith('-status-card')) problems.push(`refusing the status card left out: ${missing.join(', ')}`);
    if (warns.length !== 1 || !warns[0].includes('-status-card')) problems.push(`expected one warning about the status card, got ${warns.length}`);
  }
  // the new registry has one of the names already (e.g. the cards loaded twice): it is left as it is
  {
    const { ctx, first, warns } = load();
    const tags = Object.keys(first.defined);
    const second = registry();
    const other = class {};
    const taken = tags.find((t) => t.endsWith('-status-card'));
    second.define(taken, other);
    ctx.customElements = second;
    await wait(300);
    if (second.get(taken) !== other) problems.push('a name the new registry has already was defined again');
    if (tags.some((t) => !second.get(t))) problems.push('a name was left out next to the one already there');
    if (warns.length) problems.push(`a name already there gave a warning: ${warns.join(' | ')}`);
  }
  // no swap within a minute: the check stops, a later swap is not followed
  {
    const { ctx, clock } = load();
    clock.skip = 61000;
    await wait(300);
    const late = registry();
    ctx.customElements = late;
    await wait(300);
    if (Object.keys(late.defined).length) problems.push('the check still ran after a minute');
  }
  problems.forEach((p) => console.log(`FAIL ${p}`));
  console.log(problems.length ? `PROBLEMS: ${problems.length}` : 'ALL OK');
  process.exitCode = problems.length ? 1 : 0;
})();
