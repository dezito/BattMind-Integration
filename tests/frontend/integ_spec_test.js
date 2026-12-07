// BattMind's own card rules (SPEC in the integration region): the length of the next sale and charge, the cheapest hours,
// savings today and this week in Home Assistant's time zone (the reset on the 1st, the retry), and the calendar card's days
// in Home Assistant's time zone. Runs for BattMind only (other repositories' cards have their own SPEC); the card file's
// SPEC and helpers are read with vm.runInContext.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
// the clock is fixed; the tests set it where they need an instant
let NOW = new Date(2026, 11, 1, 10, 0).getTime();
class FakeDate extends Date {
  constructor(...a) { if (a.length === 0) super(NOW); else super(...a); }
  static now() { return NOW; }
}
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error: console.log }, Date: FakeDate, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval, clearInterval, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const tag = (s) => Object.keys(defined).find((t) => t.endsWith(`-${s}`) && !t.startsWith('ll-')) || `em-${s}`;
const PREFIX = tag('chart-card').replace(/-chart-card$/, '');
if (PREFIX !== 'battmind' || !defined['battmind-status-card']) { console.log(`skipped: BattMind's SPEC rules (prefix ${PREFIX})`); process.exit(0); }
const SPEC = vm.runInContext('SPEC', ctx);
const INSIGHT = vm.runInContext('INSIGHT_TXT', ctx).en;
const zoneMidnight = vm.runInContext('zoneMidnight', ctx), zoneWall = vm.runInContext('zoneWall', ctx);
const Status = defined['battmind-status-card'], Calendar = defined['battmind-calendar-card'];
const H = 3600000, MIN = 60000;
const settle = () => new Promise((r) => setImmediate(r));
const results = [];
const check = (name, ok, detail = '') => { results.push(ok); console.log(`${name.padEnd(66)} ${ok ? 'ok  ' : 'FAIL'}${ok ? '' : `  ${detail}`}`); };
const L = (h, m, d = 1) => new Date(2026, 11, d, h, m).getTime(); // local wall clock, as the card's own formatting reads it
const iso = (t) => new Date(t).toISOString();
const integ = { base: 'battmind', action: 'sensor.battmind_powerwall_action', rule: 'sensor.battmind_current_charging_rule' };
const card = (states, cfg, hass = {}) => {
  const c = new Status();
  c._h = Object.assign({ states, config: { time_zone: 'Europe/Copenhagen', currency: 'USD' }, locale: { language: 'en' } }, hass);
  c._c = cfg;
  return c;
};
const boxes = (states, cfg) => {
  const out = SPEC.insights(card(states, cfg), integ);
  return { charge: out.find((b) => b.l === INSIGHT.next_charge), sale: out.find((b) => b.l === INSIGHT.next_sale), cheapest: out.find((b) => b.l === INSIGHT.cheapest) };
};
const action = (attrs) => ({ 'sensor.battmind_powerwall_action': { state: 'x', attributes: attrs }, 'sensor.battmind_current_charging_rule': { state: 'x', attributes: {} } });
// price rows from `from`, one per `step`; `buy` is a function of the index
const rows = (from, step, count, buy = () => 1) => Array.from({ length: count }, (_, i) => ({ time: iso(from + i * step), buy: buy(i) }));
const QUARTERS = rows(L(11, 0), 15 * MIN, 80);

// ---- next sale: the periods listed, each as long as the price grid at its time ----
{
  const b = boxes(action({ price_chart: QUARTERS, force_discharge_timestamps: [L(18, 15)].map(iso) }));
  check('sale: a single quarter is 15 min', b.sale.v === 'at 18:15' && b.sale.s.includes('15 min'), JSON.stringify(b.sale));
}
{
  const b = boxes(action({ price_chart: QUARTERS, force_discharge_timestamps: [L(18, 0)].map(iso) }));
  check('sale: a :00 entry on a quarter-hour grid is 15 min', b.sale.s.includes('15 min') && !/\d h\b/.test(b.sale.s), JSON.stringify(b.sale));
}
{
  // scattered quarters: the total is the sum of the periods listed; the gaps between them are not selling
  const b = boxes(action({ price_chart: QUARTERS, force_discharge_timestamps: [L(18, 0), L(19, 30), L(21, 15)].map(iso) }));
  check('sale: scattered quarters sum to 45 min, start at the first', b.sale.v === 'at 18' && b.sale.s.includes('45 min'), JSON.stringify(b.sale));
}
{
  const b = boxes(action({ price_chart: QUARTERS, force_discharge_timestamps: [L(18, 30), L(18, 45), L(19, 0)].map(iso) }));
  check('sale: 18:30, 18:45, 19:00 entries are 45 min, start with minutes', b.sale.v === 'at 18:30' && b.sale.s.includes('45 min'), JSON.stringify(b.sale));
}
{
  // hourly prices from 11:00 to 17:00, quarters from 18:00: the 16:00 hour is an hour, the 18:00 quarter 15 min
  const mixed = [...rows(L(11, 0), H, 7), ...rows(L(18, 0), 15 * MIN, 20)];
  const b = boxes(action({ price_chart: mixed, force_discharge_timestamps: [L(16, 0), L(18, 0)].map(iso) }));
  check('sale: mixed hourly and quarter grid: 60 + 15 min = 1.3 h', b.sale.v === 'at 16' && b.sale.s.includes('1.3 h'), JSON.stringify(b.sale));
}
{
  const b = boxes(action({ price_chart: QUARTERS, force_discharge_timestamps: [] }));
  check('sale: nothing listed says none planned', b.sale.v === '–' && b.sale.s === INSIGHT.none, JSON.stringify(b.sale));
}
{
  // no price grid at all: the start is known, the length is not made up
  const b = boxes(action({ force_discharge_timestamps: [L(18, 15)].map(iso) }));
  check('sale: without a price grid the length is left out', b.sale.v === 'at 18:15' && !/min| h/.test(b.sale.s), JSON.stringify(b.sale));
}

// ---- next charge: the price periods with charging, counted in the price provider's interval (charge_periods) ----
const period = (h, m, minutes) => ({ start: iso(L(h, m)), end: iso(L(h, m) + minutes * MIN) });
{
  const b = boxes(action({ charge_timestamps: [L(22, 0), L(22, 15), L(23, 0)].map(iso), charge_periods: [period(22, 0, 15), period(22, 15, 15), period(23, 0, 15)] }));
  check('charge: 15 minute prices count quarter hours', b.charge.v === 'at 22' && b.charge.s.includes('3 quarter hours with charging'), JSON.stringify(b.charge));
}
{
  const b = boxes(action({ charge_timestamps: [L(22, 0), L(23, 0)].map(iso), charge_periods: [period(22, 0, 60), period(23, 0, 60)] }));
  check('charge: hourly prices count hours', b.charge.v === 'at 22' && b.charge.s.includes('2 hours with charging'), JSON.stringify(b.charge));
}
{
  // an hourly provider before a 15 minute one: neither word fits
  const b = boxes(action({ charge_periods: [period(22, 0, 60), period(23, 0, 15)] }));
  check('charge: mixed intervals count periods', b.charge.s.includes('2 periods with charging'), JSON.stringify(b.charge));
}
{
  // at 10:00 the quarter 09:45 has ended (it used to count as charging until 10:45); an element that is no period is left out
  const b = boxes(action({ charge_periods: [period(9, 45, 15), null, { start: iso(L(12, 0)) }, period(10, 0, 15)] }));
  check('charge: an ended period is not counted, a broken one is left out', b.charge.v === 'at 10' && b.charge.s.includes('1 quarter hours with charging'), JSON.stringify(b.charge));
}
{
  const b = boxes(action({ charge_periods: [period(9, 45, 15)] }));
  check('charge: only ended periods say none planned', b.charge.v === '–' && b.charge.s === INSIGHT.none, JSON.stringify(b.charge));
}
{
  // without charge_periods (an older plan): the hours of charge_timestamps, as before
  const b = boxes(action({ charge_timestamps: [L(22, 0), L(23, 0)].map(iso) }));
  check('charge: without periods, two hours with charging', b.charge.v === 'at 22' && b.charge.s.includes('2 hours with charging') && !/\d h\b/.test(b.charge.s), JSON.stringify(b.charge));
}

// ---- cheapest hours: minutes when the window does not start on the hour ----
{
  const hourly = rows(L(11, 0), H, 36, (i) => (i >= 5 && i <= 7 ? 0.2 : 1.0));
  const b = boxes(action({ price_chart: hourly }));
  check('cheapest: hour-aligned window keeps the hour form', b.cheapest && b.cheapest.v === '16–19', JSON.stringify(b.cheapest));
  check('cheapest: no unit without price_unit (HA currency is USD)', b.cheapest && !/USD|\$|kWh|kr/.test(b.cheapest.s), JSON.stringify(b.cheapest));
  const withUnit = boxes(action({ price_chart: hourly }), { price_unit: 'kr' });
  check('cheapest: unit from the card config, per kWh', withUnit.cheapest && withUnit.cheapest.s.endsWith('kr/kWh'), JSON.stringify(withUnit.cheapest));
}
{
  const quarter = rows(L(2, 0, 2), 15 * MIN, 48, (i) => (i >= 1 && i <= 12 ? 0.2 : 1.0));
  const b = boxes(action({ price_chart: quarter }));
  check('cheapest: a window from 02:15 shows minutes', b.cheapest && b.cheapest.v === '02:15–05:15', JSON.stringify(b.cheapest));
}

// ---- time zones: midnight, Monday and the 1st in the given zone (fixed zones, so the test machine's zone is irrelevant) ----
check('zone: New York midnight of 1 Dec is 05:00 UTC', zoneMidnight(2026, 11, 1, 'America/New_York') === Date.UTC(2026, 11, 1, 5));
check('zone: Copenhagen midnight of 1 Dec (winter) is 23:00 UTC the day before', zoneMidnight(2026, 11, 1, 'Europe/Copenhagen') === Date.UTC(2026, 10, 30, 23));
check('zone: Copenhagen midnight of 1 Jun (summer) is 22:00 UTC the day before', zoneMidnight(2026, 5, 1, 'Europe/Copenhagen') === Date.UTC(2026, 4, 31, 22));
check('zone: Auckland midnight of 1 Dec is 11:00 UTC the day before', zoneMidnight(2026, 11, 1, 'Pacific/Auckland') === Date.UTC(2026, 10, 30, 11));
{
  const w = zoneWall(Date.UTC(2026, 11, 1, 15, 0), 'America/New_York');
  check('zone: 15:00 UTC is Tuesday 10:00 in New York', w.d === 1 && w.h === 10 && w.wd === 2, JSON.stringify(w));
}

// ---- savings today and this week: New York, Tuesday 1 December 2026 10:00 local (15:00 UTC); the week began on Monday 30 Nov ----
const NY = { time_zone: 'America/New_York' };
const ID = 'sensor.battmind_analysis';
const savingsCard = (cur, fetch) => {
  const hass = { states: { [ID]: { state: String(cur), attributes: { unit_of_measurement: 'kr' } } }, config: NY, locale: { language: 'en' }, callWS: fetch };
  return card(hass.states, undefined, hass);
};
const toPts = (points) => ({ [ID]: points.map(([t, s]) => ({ lu: t / 1000, s: String(s) })) });
const beforeReset = [[Date.UTC(2026, 10, 30, 5), 120], [Date.UTC(2026, 10, 30, 12), 150]];
const withReset = [...beforeReset, [Date.UTC(2026, 11, 1, 5, 5), 0], [Date.UTC(2026, 11, 1, 12), 0.5]];
const beforeNeg = [[Date.UTC(2026, 10, 30, 5), -2], [Date.UTC(2026, 10, 30, 12), -2]];
const withResetNeg = [...beforeNeg, [Date.UTC(2026, 11, 1, 5, 5), 0], [Date.UTC(2026, 11, 1, 12), 0.5]];
const sync = async (c) => { SPEC.savings(c, integ); await settle(); return SPEC.savings(c, integ); };
const fixedFetch = (points) => async () => toPts(points);

// ---- calendar card: the days in Home Assistant's zone; 03:00 UTC on 1 December is still 30 November in New York ----
const calendarCells = (scores, nowMs) => {
  NOW = nowMs;
  const h = { states: { 'sensor.battmind_analysis': { state: 'x', attributes: { scores: scores.map(([date, saved]) => ({ date, saved })) } } }, config: NY, locale: { language: 'en' } };
  const cal = new Calendar();
  cal.setConfig({ entity: 'sensor.battmind_analysis', attribute: 'scores', value_key: 'saved', date_key: 'date' });
  cal.hass = h;
  return (cal.shadowRoot.innerHTML.match(/class="cal"/g) || []).length;
};

(async () => {
  NOW = Date.UTC(2026, 11, 1, 15, 0);
  {
    // on the 1st the sensor still shows last month's total: nothing can be told, so no value
    const r = await sync(savingsCard(150, fixedFetch(beforeReset)));
    check('savings: 1st without a reset shows no value (not last month)', r.today === null && r.week === null, JSON.stringify(r));
  }
  {
    const r = await sync(savingsCard(0.5, fixedFetch(withReset)));
    check('savings: 1st after the reset: today 0.5, week 0.5 + last 30 of Monday', r.today === 0.5 && Math.abs(r.week - 30.5) < 1e-9, JSON.stringify(r));
  }
  {
    // a read before the reset, the reset arrives, a later render (5+ minutes on) shows the values
    let hist = beforeReset, reads = 0;
    const c = savingsCard(150, async () => { reads++; return toPts(hist); });
    const before = await sync(c);
    check('savings: read before the reset shows no value', before.today === null, JSON.stringify(before));
    hist = withReset; c._h.states[ID].state = '0.5';
    NOW += 2 * MIN;
    SPEC.savings(c, integ); await settle();
    const early = SPEC.savings(c, integ);
    check('savings: pending, no second read within 5 minutes', reads === 1 && early.today === null, `reads=${reads}`);
    NOW += 4 * MIN;
    const later = await sync(c);
    check('savings: pending read again after 5 minutes, the reset shows', later.today === 0.5 && Math.abs(later.week - 30.5) < 1e-9 && reads === 2, `reads=${reads} ${JSON.stringify(later)}`);
  }
  {
    // last month's total negative: the reset is the 0 on the 1st, not a drop
    let hist = beforeNeg;
    const c = savingsCard(-2, async () => toPts(hist));
    const before = await sync(c);
    check('savings: negative last month, before the reset: no value', before.today === null && before.week === null, JSON.stringify(before));
    hist = withResetNeg; c._h.states[ID].state = '0.5';
    NOW += 6 * MIN;
    const r = await sync(c);
    check('savings: negative last month, after the reset: today 0.5, week 0.5', r.today === 0.5 && Math.abs(r.week - 0.5) < 1e-9, JSON.stringify(r));
  }
  {
    // no history at all: no guess
    const r = await sync(savingsCard(0.5, async () => ({})));
    check('savings: empty history gives no value', r.today === null && r.week === null, JSON.stringify(r));
  }
  {
    // a failed read is retried after five minutes, not kept for the whole day
    let calls = 0, fail = true;
    NOW = Date.UTC(2026, 11, 1, 15, 0);
    const c = savingsCard(0.5, async () => { calls++; if (fail) { fail = false; throw new Error('history down'); } return toPts(withReset); });
    await sync(c);
    const afterFail = SPEC.savings(c, integ);
    check('savings: an unanswered read gives no value and no second read at once', calls === 1 && afterFail.today === null && afterFail.week === null, `calls=${calls}`);
    NOW += 4 * MIN;
    SPEC.savings(c, integ);
    check('savings: no second read after 4 minutes', calls === 1, `calls=${calls}`);
    NOW += 2 * MIN;
    const r = await sync(c);
    check('savings: read again after 6 minutes and values follow', calls === 2 && r.today === 0.5, `calls=${calls} ${JSON.stringify(r)}`);
  }
  {
    const scores = [['2026-11-28', 1], ['2026-11-29', 2], ['2026-11-30', -1], ['2026-12-01', 3], ['2026-12-02', 4]];
    const cells = calendarCells(scores, Date.UTC(2026, 11, 1, 3, 0));
    check("calendar: days in Home Assistant's zone (no cell after today)", cells === 3, `cells=${cells}`);
  }

  console.log(results.every(Boolean) ? `ALL ${results.length} CHECKS OK (battmind SPEC rules)` : `FAILED: ${results.filter((x) => !x).length} of ${results.length}`);
  process.exitCode = results.every(Boolean) ? 0 : 1;
})().then(() => process.exit(process.exitCode || 0));
