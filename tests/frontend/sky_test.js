// What is behind the gauge in each battery state, the panel per section, and the start-up effect being gone.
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
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
if (PREFIX === 'cjp') { console.log('skipped: BattMind-only checks (solar charging, gauge sky, calendar, savings tiles)'); process.exit(0); }
const E = helperOf(ctx);
const status = (states) => { const el = new defined[tag('status-card')](); el.setConfig({ entities: ['soc', 'battery_power', 'home_power', 'solar_power', 'grid_power'].map((k) => `sensor.battmind_demo_${k}`) }); el.hass = { states, locale: { language: 'da' }, themes: { darkMode: true } }; return el.shadowRoot.innerHTML; };
const sky = (h) => (/class="ripin"/.test(h) ? 'lilla pulser ind (net)' : (/class="ripple"/.test(h) && /<radialGradient id="rg"><stop offset="0" stop-color="#10b981"/.test(h)) ? 'grønne pulser ud (salg)' : /class="ripple"/.test(h) ? 'orange pulser ud' : /class="rays"/.test(h) ? 'solstråler' : 'intet')
  + ` | ring-opacity ${(h.match(/offset=".72"[^>]*stop-opacity="([.\d]+)"/) || [])[1] || '-'}` + ` | nordlys ${(h.match(/--a1:(#[0-9a-f]+)/) || [])[1] || '-'}`;
const noGrid = (states) => { const el = new defined[tag('status-card')](); el.setConfig({ entities: ['soc', 'battery_power', 'home_power', 'solar_power'].map((k) => `sensor.battmind_demo_${k}`) }); el.hass = { states, locale: { language: 'da' }, themes: { darkMode: true } }; return el.shadowRoot.innerHTML; };
const base = E.demoStates('solar');
const set = (o) => { const s = Object.assign({}, base); for (const [k, v] of Object.entries(o)) { const id = `sensor.battmind_demo_${k}`; s[id] = Object.assign({}, s[id], { state: String(v) }); } return s; };
// battery power: negative = charging (the card learns the sign from home ≈ solar + battery discharge)
console.log('lader fra solen      :', sky(status(set({ battery_power: -2400, solar_power: 3550, home_power: 850, grid_power: -300 }))));
console.log('aflader              :', sky(status(set({ battery_power: 1200, solar_power: 0, home_power: 1650, grid_power: 450 }))));
console.log('i ro (sol skinner)   :', sky(status(set({ battery_power: 0, solar_power: 3550, home_power: 850, grid_power: -2700 }))));
console.log('lader fra nettet     :', sky(status(set({ battery_power: -2000, solar_power: 0, home_power: 600, grid_power: 2600 }))));
console.log('sælger til nettet    :', sky(status(set({ battery_power: 4000, solar_power: 0, home_power: 800, grid_power: -3200 }))));
console.log('uden netmåler: lader om natten     :', sky(noGrid(set({ battery_power: -2000, solar_power: 0, home_power: 600 }))));
console.log('uden netmåler: aflader mere end hus:', sky(noGrid(set({ battery_power: 4000, solar_power: 0, home_power: 800 }))));
console.log('uden netmåler: aflader til huset   :', sky(noGrid(set({ battery_power: 700, solar_power: 0, home_power: 800 }))));
for (const sc of ['solar', 'night', 'gridcharge', 'sell', 'low', 'full']) console.log(`demo ${sc.padEnd(10)}:`, sky(status(E.demoStates(sc))));
const all = status(set({}));
console.log('start-up effect left :', /sweep|class="reveal"/.test(all), '| number count-up code left:', /requestAnimationFrame\(step\)/.test(fs.readFileSync(file, 'utf8')));
const panels = E.demoView().sections.map((s) => s.cards.find((c) => c.type === `custom:${PREFIX}-effects-panel`)).filter(Boolean);
console.log('panels:', panels.length, '| per section:', panels.map((p) => p.keys.length).join(','));
const p = new defined[tag('effects-panel')](); p.setConfig(panels[0]);
console.log('panel 1 shows:', [...p.shadowRoot.innerHTML.matchAll(/<i><\/i>([^<]+)</g)].map((m) => m[1]).join(' | '));
