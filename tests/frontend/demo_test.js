// Renders every demo card of the effects tab and checks that each effect it shows is present, that every demo card is
// known to the test, and that the effects the user removed stay gone.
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
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx);

// the cards' element names and helper object, whatever the prefix (em- in the mockup, battmind- / cjp- in the repos)
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const helperOf = (c) => c.__emChart || c[Object.keys(c).find((k) => /^__\w+Cards$/.test(k))];
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
const MIRROR = defined['ll-strategy-dashboard-em-mirror'];
const E = helperOf(ctx);
// the status card: common to every scenario, then per scenario
const statusAll = { flow: /class="flow"/, aurora: /class="aur"/, icons: /r-home/, savedToday: /Besparelse i dag/, savedWeek: /Besparelse i denne uge/, nextStep: /Næste (ladning|salg)/ };
// Cable Juice Planner's status card: no savings tiles, the charger's power instead of a home battery, and the next departure
const statusCjp = { aurora: /class="aur"/, icons: /r-other/, nextStep: /Næste afgang/ };
const statusCommon = PREFIX === 'cjp' ? statusCjp : statusAll;
const scenario = {
  solar: { rays: /class="rays"/, coins: /class="coins"/, sunChip: /chip sun/, bobUp: /bchg/ },
  night: { orangeRings: /class="ripple"/, bobDown: /bdis/ },
  gridcharge: { purpleRingsIn: /class="ripin"/, purpleAurora: /--a1:#8b5cf6/ },
  sell: { greenRings: /<radialGradient id="rg"><stop offset="0" stop-color="#10b981"/, coins: /class="coins"/ },
  low: { lowPulse: /lowp/, redAurora: /--a1:#ef4444/ },
  full: { sparkle: /class="twk"/, coins: /class="coins"/ },
  // Cable Juice Planner's status scenarios: the common checks (statusCjp) are all they need
  charging: {},
  waiting: {},
  departure: {},
  unplugged: {},
  charged: { sparkle: /class="twk"/ },
};
// the other demo cards, by title
const byTitle = [
  [/^Plan/, { glow: /url\(#glw\)/, nowDot: /class="ping"/, legendPulse: /i class="on"/, solarCurve: /stroke:#f5c518/, shade: /class="shade"/, planBoxes: /class="kpi"/ }],
  [/^Bil ·/, { glow: /url\(#glw\)/, nowDot: /class="ping"/, planBoxes: /class="kpi"/, nextTrip: /Næste tur/ }],
  [/^Historik/, { liveDot: /class="ping"/, peaks: /class="pk"/, shade: /class="shade"/ }],
  [/^Elpris/, { sparks: /class="pfx/, rain: /pfx drop/, cheapest: /BILLIGST/, nowbar: /class="nowbar"/, dashedSell: /stroke-dasharray="5 4"/, shade: /class="shade"/, zoom: /data-z=/ }],
  [/^Besparelse pr\. måned · bedste/, { best: /class="twk"/ }],
  [/^Rekordmåned/, { best: /class="twk"/, confetti: /class="cft"/ }],
  [/^What-if/, { payback: /class="ping"/ }],
  [/^Prisprognose · vifte/, { fan: /class="fan"/, zoom: /data-z=/ }],
  [/du er her/, { youAreHere: /class="you"/ }],
  [/sidste år og nøgletal/, { ghost: /class="ghost"/, tiles: /class="kpt"/, avg: /class="avg"/ }],
  [/^(Bilens batteri|Batteriniveau) · nat/, { shade: /class="shade"/, peaks: /class="pk"/ }],
  [/^Prognosefejl · varmekort/, { heatmap: /class="hm"/ }],
  [/tendens/, { trend: /class="trend"/ }],
  [/fremskrivning/, { projection: /class="proj"/ }],
  [/^Energi pr\. dag/, { avg: /class="avg"/, tiles: /class="kpt"/, weekendShade: /class="shade"/ }],
  [/^Forbrug pr\. time/, { peaks: /class="pk"/, shade: /class="shade"/, zoom: /data-z=/ }],
  [/^Prisprognosens fejl · flade/, { zeroFill: /class="zf"/, peaks: /class="pk"/ }],
];
const calendar = { cells: /class="cal"/, footer: /class="calf"/, total: /I alt, \d+ dage/ };
// effects the user removed: they must not come back
const removed = { startSweep: /sweep|class="reveal"/, scale: /class="tk"/, liquid: /class="wave"/, stars: /class="star"/, countdownLine: /class="ants"/,
  countdownRing: /class="ring"/, road: /class="road"/, nowColumn: /class="nowcol"/, eventPins: /class="evt"/, lightPulse: /class="shim"/, fullChargePin: /Fuldt opladet/ };
const wait = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  const view = E.demoView();
  let fail = 0, n = 0;
  for (const sec of view.sections) for (const card of sec.cards) {
    if (card.type !== `custom:${PREFIX}-demo-card`) continue;
    n++;
    const sc = card.scenario;
    const hass = { states: Object.assign({}, E.demoStates(sc)), locale: { language: 'da' }, themes: { darkMode: true }, config: { currency: 'DKK' }, callWS: async (m) => E.demoHistory(m) };
    const tag = card.card.type.replace('custom:', '');
    const el = new defined[tag](); el.setConfig(card.card); el.hass = hass; if (el._regen) await el._regen();
    await wait(); // the status card reads the savings history asynchronously
    const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
    const title = (card.card.header || {}).title || '';
    let name, sets;
    if (tag.endsWith('-status-card')) { name = `Status/${sc}`; sets = [statusCommon, scenario[sc]]; }
    else if (tag.endsWith('-calendar-card')) { name = 'Kalender'; sets = [calendar]; }
    else { const hit = byTitle.find(([re]) => re.test(title)); name = title || tag; sets = hit ? [hit[1]] : null; }
    if (!sets || sets.some((s) => !s)) { fail++; console.log(`${name.padEnd(46)} UNKNOWN DEMO CARD (add it to the test)`); continue; }
    // the legend pulses only while an on/off series (charging, selling) is on right now: expected only in those hours
    const act = (hass.states[PREFIX === 'cjp' ? 'sensor.cjp_demo_charger_action' : 'sensor.battmind_demo_powerwall_action'] || {}).attributes || {}, hr0 = new Date(); hr0.setMinutes(0, 0, 0);
    const onNow = [...(act.charge_timestamps || []), ...(act.force_discharge_timestamps || [])].some((t) => Math.abs(new Date(t).getTime() - hr0.getTime()) < 6e4);
    const res = sets.flatMap((s) => Object.entries(s).filter(([k]) => k !== 'legendPulse' || onNow).map(([k, re]) => [k, re.test(html)]));
    if (sets.some((s) => s.legendPulse) && !onNow) res.push(['legendPulseOff(nothing on now)', !/i class="on"/.test(html)]);
    const back = Object.entries(removed).filter(([, re]) => re.test(html)).map(([k]) => k);
    const bad = /NaN|undefined|Infinity/.test(html);
    const missing = res.filter(([, ok]) => !ok).map(([k]) => k);
    if (bad || missing.length || back.length) fail++;
    console.log(`${name.slice(0, 46).padEnd(46)} ${missing.length || back.length || bad ? 'FAIL' : 'ok  '} ${res.map(([k, ok]) => `${k}${ok ? '✓' : '✗'}`).join(' ')}${back.length ? ` | REMOVED EFFECT BACK: ${back.join(', ')}` : ''}${bad ? ' | NaN/undefined' : ''}`);
  }
  console.log(fail ? `FAILED: ${fail} of ${n} demo cards` : `ALL ${n} DEMO CARDS OK`);
})();
