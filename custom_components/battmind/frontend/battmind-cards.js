/* Dashboard cards for one integration: a chart card that draws apexcharts-card configurations with its own SVG
 * renderer (no chart library), a config-template-card replacement, a status card, the demo cards and effect
 * switches of the debug tab, and the debug tab's view strategy.
 *
 * The code between the shared markers is the same in BattMind and Cable Juice Planner and must stay so: a general
 * change is made in both repositories. Each integration's own parts are in the integration region below (the SPEC
 * object). See docs/development/dashboard-cards.md.
 *
 * Supported apexcharts-card options: series (data_generator, data, type line/area/column, curve, color, opacity,
 * stroke_width, stroke_dash, unit, float_precision, yaxis_id, extend_to, group_by, color_threshold, show.*),
 * all_series_config, yaxis (id, min, max incl. ~soft, decimals, opposite, show, apex_config.title incl. style.color/tickAmount),
 * graph_span, span (start, end, offset; own: trim_to), now, header (title, show_states, colorize_states), stacked,
 * experimental.brush (zoom tabs), show.last_updated and apex_config (chart.height, stroke.curve/dashArray/width,
 * markers.size/discrete, dataLabels.enabled, tooltip.enabledOnSeries/x.format/x.formatter, xaxis.labels.format/
 * formatter, xaxis.tickAmount, legend.show, fill gradient colorStops, noData.text).
 */
/* ---- shared ---- */
const H = 3600000, DAY = 86400000;
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const PALETTE = ['#2a8cff', '#22c55e', '#f5a524', '#ef4444', '#8b5cf6', '#06b6d4', '#ec4899', '#84cc16'];
const TXT = {
  da: { now: 'nu', all: 'Alt', nodata: 'Ingen data', updated: 'Opdateret', err: 'fejl i data', on: 'Til', off: 'Fra', back: 'Tilbage', fwd: 'Frem', all_on: 'Alle til', all_off: 'Alle fra', replay: '↻ Afspil' },
  en: { now: 'now', all: 'All', nodata: 'No data', updated: 'Updated', err: 'data error', on: 'On', off: 'Off', back: 'Back', fwd: 'Forward', all_on: 'All on', all_off: 'All off', replay: '↻ Replay' },
  de: { now: 'jetzt', all: 'Alle', nodata: 'Keine Daten', updated: 'Aktualisiert', err: 'Datenfehler', on: 'An', off: 'Aus', back: 'Zurück', fwd: 'Vor', all_on: 'Alle an', all_off: 'Alle aus', replay: '↻ Abspielen' },
  pl: { now: 'teraz', all: 'Wszystko', nodata: 'Brak danych', updated: 'Zaktualizowano', err: 'błąd danych', on: 'Wł.', off: 'Wył.', back: 'Wstecz', fwd: 'Dalej', all_on: 'Wszystkie wł.', all_off: 'Wszystkie wył.', replay: '↻ Odtwórz' },
  uk: { now: 'зараз', all: 'Усе', nodata: 'Немає даних', updated: 'Оновлено', err: 'помилка даних', on: 'Увімк.', off: 'Вимк.', back: 'Назад', fwd: 'Вперед', all_on: 'Усі увімк.', all_off: 'Усі вимк.', replay: '↻ Відтворити' },
};

const pt = (v) => {
  if (v === null || v === undefined || v === '') return NaN;
  if (typeof v === 'number') return v;
  if (v instanceof Date) return v.getTime();
  // WebKit (iOS) rejects a space separator and more than 3 fractional digits.
  return new Date(String(v).replace(' ', 'T').replace(/(\.\d{3})\d+/, '$1')).getTime();
};
const esc = (s) => String(s === null || s === undefined ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const isObj = (o) => o && typeof o === 'object' && !Array.isArray(o);
const toNum = (v) => { const x = Number(v); return v === null || v === undefined || v === '' || !isFinite(x) ? null : x; };
const merge = (a, b) => {
  const out = Object.assign({}, a);
  for (const [k, v] of Object.entries(b || {})) out[k] = isObj(v) && isObj(out[k]) ? merge(out[k], v) : v;
  return out;
};
const DUR = { ms: 1, s: 1e3, sec: 1e3, m: 6e4, min: 6e4, h: H, hour: H, d: DAY, day: DAY, w: 7 * DAY, week: 7 * DAY, month: 30 * DAY, y: 365 * DAY, year: 365 * DAY };
const parseDur = (v) => {
  if (typeof v === 'number') return v;
  const m = /^\s*([+-]?\d+(?:\.\d+)?)\s*([a-z]+)\s*$/i.exec(String(v === null || v === undefined ? '' : v));
  if (!m) return null;
  const u = DUR[m[2].toLowerCase()];
  return u ? Number(m[1]) * u : null;
};
const startOf = (t, u) => {
  const d = new Date(t);
  if (u === 'minute') d.setSeconds(0, 0);
  else if (u === 'hour') d.setMinutes(0, 0, 0);
  else if (u === 'day') d.setHours(0, 0, 0, 0);
  else if (u === 'week' || u === 'isoWeek') { d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - ((d.getDay() + 6) % 7)); }
  else if (u === 'month') { d.setHours(0, 0, 0, 0); d.setDate(1); }
  else if (u === 'year') { d.setHours(0, 0, 0, 0); d.setMonth(0, 1); }
  return d.getTime();
};
const addUnit = (t, u, n) => {
  const d = new Date(t);
  if (u === 'minute') d.setMinutes(d.getMinutes() + n);
  else if (u === 'hour') d.setHours(d.getHours() + n);
  else if (u === 'day') d.setDate(d.getDate() + n);
  else if (u === 'week' || u === 'isoWeek') d.setDate(d.getDate() + 7 * n);
  else if (u === 'month') d.setMonth(d.getMonth() + n);
  else if (u === 'year') d.setFullYear(d.getFullYear() + n);
  return d.getTime();
};
const fmtDate = (t, f, lang) => {
  const d = new Date(t), p = (n) => String(n).padStart(2, '0');
  const loc = (o) => d.toLocaleString(lang, o);
  return String(f).replace(/yyyy|yy|MMMM|MMM|MM|M|dddd|ddd|dd|d|HH|H|hh|h|mm|ss|TT|tt/g, (k) => ({
    yyyy: d.getFullYear(), yy: String(d.getFullYear()).slice(2), MMMM: loc({ month: 'long' }), MMM: loc({ month: 'short' }).replace('.', ''),
    MM: p(d.getMonth() + 1), M: d.getMonth() + 1, dddd: loc({ weekday: 'long' }), ddd: loc({ weekday: 'short' }).replace('.', ''),
    dd: p(d.getDate()), d: d.getDate(), HH: p(d.getHours()), H: d.getHours(), hh: p(d.getHours() % 12 || 12), h: d.getHours() % 12 || 12,
    mm: p(d.getMinutes()), ss: p(d.getSeconds()), TT: d.getHours() < 12 ? 'AM' : 'PM', tt: d.getHours() < 12 ? 'am' : 'pm',
  }[k]));
};
const evalFn = (v) => {
  if (typeof v !== 'string' || !v.trim().startsWith('EVAL:')) return typeof v === 'function' ? v : null;
  try { return new Function(`return (${v.trim().slice(5)});`)(); } catch (e) { console.warn('em-chart EVAL', e); return null; }
};
const fnCache = new Map();
const generator = (code) => {
  // a template that changes its code with every state would add one function per state: keep the cache bounded
  if (fnCache.size > 300) fnCache.clear();
  if (!fnCache.has(code)) fnCache.set(code, new AsyncFunction('entity', 'start', 'end', 'hass', 'moment', code));
  return fnCache.get(code);
};
const lowerBound = (arr, t) => { let lo = 0, hi = arr.length; while (lo < hi) { const m = (lo + hi) >> 1; if (arr[m][0] < t) lo = m + 1; else hi = m; } return lo; };
const niceStep = (range, n) => {
  const raw = range / Math.max(1, n), p = Math.pow(10, Math.floor(Math.log10(raw || 1))), x = raw / p;
  return (x <= 1 ? 1 : x <= 2 ? 2 : x <= 2.5 ? 2.5 : x <= 5 ? 5 : 10) * p;
};

/* ---------- path helpers ---------- */
const linePath = (pts, curve) => {
  if (!pts.length) return '';
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  if (curve === 'stepline') { for (let i = 1; i < pts.length; i++) d += `H${pts[i][0].toFixed(1)}V${pts[i][1].toFixed(1)}`; return d; }
  if (curve !== 'smooth' || pts.length < 3) { for (let i = 1; i < pts.length; i++) d += `L${pts[i][0].toFixed(1)},${pts[i][1].toFixed(1)}`; return d; }
  // monotone cubic (Fritsch-Carlson): smooth without overshooting the data
  const n = pts.length, dx = [], m = [], s = [];
  for (let i = 0; i < n - 1; i++) { dx[i] = pts[i + 1][0] - pts[i][0]; s[i] = dx[i] ? (pts[i + 1][1] - pts[i][1]) / dx[i] : 0; }
  m[0] = s[0]; m[n - 1] = s[n - 2];
  for (let i = 1; i < n - 1; i++) m[i] = s[i - 1] * s[i] <= 0 ? 0 : (3 * (dx[i - 1] + dx[i])) / ((2 * dx[i] + dx[i - 1]) / s[i - 1] + (dx[i] + 2 * dx[i - 1]) / s[i]);
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    d += `C${(pts[i][0] + h).toFixed(1)},${(pts[i][1] + m[i] * h).toFixed(1)} ${(pts[i + 1][0] - h).toFixed(1)},${(pts[i + 1][1] - m[i + 1] * h).toFixed(1)} ${pts[i + 1][0].toFixed(1)},${pts[i + 1][1].toFixed(1)}`;
  }
  return d;
};
/* The integration entry a set of entities belongs to: its rule, action and analysis sensors (SPEC names them). */
const findIntegration = (h, ids, cfg) => {
  if (!h || !h.states) return null;
  cfg = cfg || {};
  // the rule sensor of an entry: an id ending in the rule suffix that the entity registry gives to this integration
  // (whatever prefix the entry has), else one matching its usual name (entities without a registry entry, such as the
  // demo entities); the card's other entities must start with the same base
  const regs = h.entities || {};
  const rules = Object.keys(h.states).filter((k) => k.startsWith('sensor.') && k.endsWith(SPEC.ruleSuffix) && (regs[k] ? regs[k].platform === SPEC.domain : SPEC.rule.test(k)));
  let best = null;
  for (const k of rules) {
    const base = k.slice(7, -SPEC.ruleSuffix.length);
    if (ids.some((e) => String(String(e).split('.')[1] || '').startsWith(`${base}_`)) && (!best || base.length > best.length)) best = base;
  }
  if (!best && cfg.rule && String(cfg.rule).endsWith(SPEC.ruleSuffix)) best = String(cfg.rule).slice(7, -SPEC.ruleSuffix.length);
  if (!best) return null;
  const rule = cfg.rule || `sensor.${best}${SPEC.ruleSuffix}`;
  const action = cfg.action || SPEC.actions.map((s) => `sensor.${best}_${s}`).find((e) => h.states[e]);
  const reg = h.entities && h.entities[rule], dev = reg && reg.device_id && h.devices && h.devices[reg.device_id];
  return { base: best, rule: h.states[rule] ? rule : null, action, analysis: h.states[`sensor.${best}_${SPEC.analysis}`], label: SPEC.label, device: dev ? dev.name_by_user || dev.name : null };
};
/* A history-graph card as a chart card: the recorder history of each entity, one y-axis per unit. */
const historyToChart = (o, hass, extra) => {
  const ents = (o.entities || []).map((e) => (typeof e === 'string' ? { entity: e } : e)).filter((e) => e && e.entity);
  const units = [];
  const series = ents.map((e) => {
    const a = (hass.states[e.entity] || {}).attributes || {}, u = a.unit_of_measurement || '';
    if (!units.includes(u)) units.push(u);
    const reg = hass.entities && hass.entities[e.entity];
    return { entity: e.entity, name: typeof e.name === 'string' ? e.name : a.friendly_name || e.entity, history: true, unit: u ? ` ${u}` : '',
      float_precision: reg && typeof reg.display_precision === 'number' ? reg.display_precision : 1, yaxis_id: `u${units.indexOf(u)}`,
      type: ents.length === 1 ? 'area' : 'line', curve: 'stepline', extend_to: 'now', opacity: 0.3, stroke_width: 2 };
  });
  const yaxis = units.map((u, i) => Object.assign({ id: `u${i}`, opposite: i > 0, apex_config: { title: { text: u } } },
    i === 0 && o.min_y_axis !== undefined ? { min: o.min_y_axis } : {}, i === 0 && o.max_y_axis !== undefined ? { max: o.max_y_axis } : {}));
  return Object.assign({ type: `custom:${SPEC.prefix}-chart-card`, header: { show: true, title: o.title || (series.length === 1 ? series[0].name : '') },
    graph_span: `${Number(o.hours_to_show) || 24}h`, now: { show: false }, yaxis, series, apex_config: { chart: { height: '240px' } } },
  o.grid_options ? { grid_options: o.grid_options } : {}, extra);
};
const ZOOM_W = { da: ['dag', 'dage', 'mdr.'], en: ['day', 'days', 'mo'], de: ['Tag', 'Tage', 'Mon.'], pl: ['dzień', 'dni', 'mies.'], uk: ['день', 'дні', 'міс.'] };
/* Zoom tabs for a chart span: 1/2/3 days up to 8 days, 7/14/30 days up to two months, then 3/6/12 months. */
const zoomOpts = (gs, lang) => {
  const l = String(lang || 'en').slice(0, 2), w = ZOOM_W[l] || ZOOM_W.en;
  // Ukrainian: 2-4 дні, otherwise днів (5 днів, 14 днів)
  const dl = (n) => `${n} ${n === 1 ? w[0] : l === 'uk' && !(n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14)) ? 'днів' : w[1]}`;
  const cand = gs <= 8 * DAY ? [1, 2, 3].map((n) => [n * DAY, dl(n)]) : gs <= 62 * DAY ? [7, 14, 30].map((n) => [n * DAY, dl(n)])
    : [[91 * DAY, `3 ${w[2]}`], [182 * DAY, `6 ${w[2]}`], [365 * DAY, `12 ${w[2]}`]];
  return cand.filter(([d]) => d < gs - H);
};
/* An x axis that encodes a quantity (kW, %, °C) through its label formatter: a linear map fitted over many samples, so
   labels rounded to whole units do not shift it, and a window that does not start at a whole unit still maps right. */
const xQuantity = (xf, vs, ve, fake) => {
  const num = (s) => { const m = String(s === undefined || s === null ? '' : s).match(/-?\d+(?:[.,]\d+)?/); return m ? Number(m[0].replace(',', '.')) : NaN; };
  const pts = [];
  for (let i = 0; i <= 120; i++) { const t = vs + ((ve - vs) * i) / 120; let s = null; try { s = xf(t, t, fake); } catch (e) { s = null; } const v = num(s); if (isFinite(v)) pts.push([i / 120, v]); }
  if (pts.length < 10) return null;
  const n = pts.length, mu = pts.reduce((s, p) => s + p[0], 0) / n, mv = pts.reduce((s, p) => s + p[1], 0) / n;
  let sxx = 0, sxy = 0; for (const p of pts) { sxx += (p[0] - mu) ** 2; sxy += (p[0] - mu) * (p[1] - mv); }
  if (!sxx || !sxy) return null;
  const b = sxy / sxx, a = mv - b * mu;
  let unit = ''; try { unit = String(xf(ve, ve, fake)).replace(/-?\d+(?:[.,]\d+)?/, '').trim(); } catch (e) { unit = ''; }
  return { unit, perMs: b / (ve - vs), toT: (v) => vs + ((v - a) / b) * (ve - vs) };
};
/* Renders markup into a shadow root by updating the existing DOM in place: elements that stay the same are kept, so
   their CSS and SVG animations keep running instead of starting over (no jump when a value updates). */
const morphChildren = (from, to) => {
  const fc = [...from.childNodes], tc = [...to.childNodes];
  tc.forEach((n, i) => { if (i < fc.length) morph(fc[i], n); else from.appendChild(n.cloneNode(true)); });
  for (let i = tc.length; i < fc.length; i++) fc[i].remove();
};
const morph = (a, b) => {
  if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName) { a.replaceWith(b.cloneNode(true)); return; }
  if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
  for (const at of [...a.attributes]) if (!b.hasAttribute(at.name)) a.removeAttribute(at.name);
  for (const at of [...b.attributes]) if (a.getAttribute(at.name) !== at.value) a.setAttribute(at.name, at.value);
  morphChildren(a, b);
};
const renderInto = (root, html) => {
  if (!root.firstChild || typeof document === 'undefined') { root.innerHTML = html; return; }
  try {
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    morphChildren(root, tpl.content);
  } catch (e) {
    // never leave a broken card: fall back to a full redraw
    console.warn('em-cards: in-place update failed, redrawing', e);
    root.innerHTML = html;
  }
};
/* Every effect has a key; a card skips the ones listed in effects_off (effects: false turns all off). */
const EFFECTS = [
  ['stripe', 'Lysstribe langs buen ved op- og afladning'],
  ['low', 'Rød puls ved lavt batteri'], ['full', 'Stjerner ved fuldt batteri'], ['sky', 'Effekt bag måleren (sol, afladning, net)'],
  ['aurora', 'Nordlys bag statuskortet'], ['flow', 'Energiflow mellem chipsene'], ['coins', 'Mønter ved salg'],
  ['icons', 'Ikoner ånder og vipper'], ['spotlight', 'BILLIGST / DYREST'], ['particles', 'Gnister og bobler'],
  ['rain', 'Regn ved negative priser'], ['sunsparks', 'Solgløder'], ['nowbar', 'Søjlen for lige nu ånder'],
  ['planglow', 'Glød under plan-kurven'], ['nowdot', 'Puls ved nu'],
  ['best', 'Bedste måned gløder'], ['confetti', 'Konfetti ved rekordmåned'],
  ['payback', 'Puls ved tilbagebetaling'],
  ['peaks', 'Top og bund på kurven'], ['avgline', 'Gennemsnitslinje på søjlerne'], ['zerofill', 'Flade mod nul-linjen'],
  ['fan', 'Prisprognose som vifte'], ['youhere', '"Du er her" på kurverne'], ['ghost', 'Sidste år bag søjlerne'], ['kpitiles', 'Nøgletal over søjlegraferne'],
  ['heatmap', 'Prognosefejl som varmekort'], ['trend', 'Tendens i punktgraferne'], ['projection', 'Fremskrivning af kapaciteten'],
  ['shade', 'Skygge over nat og weekend'], ['sync', 'Fælles markør på tværs af graferne'], ['legendpulse', 'Puls i forklaringen'], ['hover', 'Søjlen under markøren fremhæves'],
  ['livedot', 'Levende prik i historik'], ['progress', 'Glans på fremdriftsbjælken'],
];
const fxOn = (c, k) => !!c && c.effects !== false && !(Array.isArray(c.effects_off) && c.effects_off.includes(k));
const SOLAR_TXT = { da: 'Solopladning', en: 'Solar charging', de: 'Solarladung', pl: 'Ładowanie słoneczne', uk: 'Сонячне заряджання' };
const SOLAR_COL = '#f5c518';
const LTXT = {
  da: { per: 'pr.', cap80: '80 % af start omkring {y}', nodecl: 'Ingen målbar nedgang endnu', now: 'Nu', today: 'I dag', prev: 'mod', running: 'i gang', lastyear: 'sidste år' },
  en: { per: 'per', cap80: '80 % of start around {y}', nodecl: 'No measurable decline yet', now: 'Now', today: 'Today', prev: 'vs', running: 'so far', lastyear: 'last year' },
  de: { per: 'pro', cap80: '80 % des Startwerts um {y}', nodecl: 'Noch kein messbarer Rückgang', now: 'Jetzt', today: 'Heute', prev: 'ggü.', running: 'bisher', lastyear: 'Vorjahr' },
  pl: { per: 'na', cap80: '80 % wartości początkowej około {y}', nodecl: 'Brak mierzalnego spadku', now: 'Teraz', today: 'Dziś', prev: 'vs', running: 'w toku', lastyear: 'rok temu' },
  uk: { per: 'на', cap80: '80 % від початкового близько {y}', nodecl: 'Вимірного спаду ще немає', now: 'Зараз', today: 'Сьогодні', prev: 'проти', running: 'триває', lastyear: 'торік' },
};
const AVG_TXT = { da: 'gns.', en: 'avg', de: 'Ø', pl: 'śr.', uk: 'сер.' };
const SPOT_TXT = { da: ['BILLIGST', 'DYREST'], en: ['CHEAPEST', 'PRICIEST'], de: ['GÜNSTIGST', 'TEUERST'], pl: ['NAJTANIEJ', 'NAJDROŻEJ'], uk: ['НАЙДЕШЕВШЕ', 'НАЙДОРОЖЧЕ'] };
const segments = (pts) => { const out = []; let cur = []; for (const p of pts) { if (p[1] === null || !isFinite(p[1])) { if (cur.length) out.push(cur); cur = []; } else cur.push(p); } if (cur.length) out.push(cur); return out; };

const CSS = `
:host{display:block}
ha-card{padding:16px 16px 12px;overflow:hidden;box-sizing:border-box;height:100%;
 --em-fg:var(--primary-text-color);--em-fg2:var(--secondary-text-color);--em-bg:var(--card-background-color,#fff);
 --em-surface:color-mix(in srgb,var(--primary-text-color) 5%,transparent);--em-line:color-mix(in srgb,var(--primary-text-color) 9%,transparent);color:var(--em-fg)}
ha-card.ap-glass{background:radial-gradient(130% 90% at 0% 0%,color-mix(in srgb,var(--primary-color) 16%,transparent),transparent 62%),color-mix(in srgb,var(--card-background-color,#fff) 72%,transparent);
 -webkit-backdrop-filter:blur(18px) saturate(160%);backdrop-filter:blur(18px) saturate(160%);border:1px solid color-mix(in srgb,var(--primary-text-color) 12%,transparent);border-radius:24px}
ha-card.ap-night{background:linear-gradient(180deg,#1c1c1e 0%,#0b0b0d 100%);border:1px solid rgba(255,255,255,.06);border-radius:28px;
 --em-fg:#fff;--em-fg2:#8e8e93;--em-bg:#141416;--em-surface:rgba(255,255,255,.06);--em-line:rgba(255,255,255,.09);color:#fff}
.hd{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap}
.tt{font-size:11px;font-weight:600;line-height:1.5;letter-spacing:1.6px;text-transform:uppercase;color:var(--em-fg2);min-width:0;flex:1 1 200px}
.lbl{font-size:11px;font-weight:600;letter-spacing:1.6px;text-transform:uppercase;color:var(--em-fg2);flex:0 0 auto}
.hr{display:flex;align-items:center;gap:10px;flex-wrap:wrap;justify-content:flex-end;flex:0 1 auto}
.seg{display:inline-flex;padding:3px;border-radius:11px;background:var(--em-surface);border:1px solid var(--em-line);gap:2px;flex:0 0 auto}
.seg button{all:unset;cursor:pointer;padding:4px 10px;border-radius:8px;font-size:12px;font-weight:600;color:var(--em-fg2);line-height:16px;transition:background .15s,color .15s}
.seg button[aria-pressed=true]{background:var(--card-background-color,#fff);color:var(--em-fg);box-shadow:0 1px 3px rgba(0,0,0,.18)}
.ap-night .seg button[aria-pressed=true]{background:rgba(255,255,255,.14);color:#fff}
.seg button:focus-visible{outline:2px solid var(--primary-color)}
.states{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:8px}
.st .v{font-size:22px;font-weight:300;letter-spacing:-.5px;font-variant-numeric:tabular-nums;line-height:1.1}
.st .v small{font-size:12px;color:var(--em-fg2);font-weight:400;margin-left:2px}
.st .n{font-size:11px;color:var(--em-fg2);letter-spacing:.3px}
.plot{position:relative;margin-top:10px;touch-action:pan-y;user-select:none;-webkit-user-select:none}
.plot svg{display:block;overflow:visible}
.ax{font-size:10.5px;fill:var(--em-fg2);font-variant-numeric:tabular-nums}
.axt{font-size:10.5px;font-weight:700;fill:var(--em-fg2);letter-spacing:.3px}
.grid{stroke:var(--em-line);stroke-width:1}
.sep{stroke:var(--em-line);stroke-dasharray:3 3}
.tip{position:absolute;top:4px;left:0;pointer-events:none;min-width:150px;max-width:280px;background:color-mix(in srgb,var(--card-background-color,#fff) 92%,transparent);
 -webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border:1px solid var(--em-line);border-radius:12px;padding:7px 10px;font-size:12px;
 box-shadow:0 8px 24px rgba(0,0,0,.18);opacity:0;transition:opacity .1s;z-index:3}
.ap-night .tip{background:rgba(40,40,44,.92)}
.tip .t{font-weight:700;margin-bottom:4px;white-space:nowrap}
.tip .r{display:flex;align-items:center;gap:7px;line-height:1.55;white-space:nowrap}
.tip .r i{width:8px;height:8px;border-radius:3px;flex:0 0 auto}
.tip .r span{overflow:hidden;text-overflow:ellipsis;color:var(--em-fg2)}
.tip .r b{margin-left:auto;padding-left:10px;font-variant-numeric:tabular-nums}
.legend{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.legend button{all:unset;cursor:pointer;display:inline-flex;align-items:center;gap:5px;padding:2px 8px 2px 7px;border-radius:999px;font-size:11px;
 background:var(--em-surface);border:1px solid var(--em-line);color:var(--em-fg);transition:opacity .15s}
.legend button i{width:9px;height:9px;border-radius:3px}
.legend button[aria-pressed=false]{opacity:.42}
.legend button b{font-weight:600;font-variant-numeric:tabular-nums}
.foot{display:flex;justify-content:space-between;gap:8px;margin-top:6px;font-size:11px;color:var(--em-fg2)}
.warn{color:var(--warning-color,#e8730c)}
.nav{all:unset;cursor:pointer;padding:0 6px;color:var(--em-fg2);font-size:15px}
.empty{display:flex;align-items:center;justify-content:center;color:var(--em-fg2);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:6px;margin-top:10px}
.kpi{all:unset;box-sizing:border-box;cursor:pointer;display:flex;flex-direction:column;gap:1px;min-width:0;padding:6px 9px 6px;border-radius:12px;background:var(--em-surface);border:1px solid var(--em-line);transition:background .15s,transform .12s}
.kpi:hover{background:color-mix(in srgb,var(--c) 9%,var(--em-surface))}
.kpi:active{transform:scale(.97)}
.kpi:focus-visible{outline:2px solid var(--primary-color)}
.kpi .l{font-size:9.5px;letter-spacing:.6px;text-transform:uppercase;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi .v{font-size:15px;font-weight:700;color:var(--c);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums;margin-top:2px}
.kpi .v.none{color:var(--em-fg2);font-weight:500}
.kpi .s{font-size:11px;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ping{transform-box:fill-box;transform-origin:center;animation:em-ping 2.2s ease-out infinite}
@keyframes em-ping{0%{transform:scale(1);opacity:.55}100%{transform:scale(3);opacity:0}}
.twk{transform-box:fill-box;transform-origin:center;opacity:0;animation:em-twinkle 2.4s ease-in-out infinite}
@keyframes em-twinkle{0%,100%{opacity:0;transform:scale(.3)}50%{opacity:1;transform:scale(1)}}
.spot{animation:em-breathe 3.2s ease-in-out infinite}
@keyframes em-breathe{0%,100%{opacity:.55}50%{opacity:1}}
.haze{animation:em-haze 1.6s ease-in-out infinite alternate}
@keyframes em-haze{from{opacity:.35;transform:translateY(0)}to{opacity:.85;transform:translateY(-2px)}}
.cft{transform-box:fill-box;transform-origin:center;animation:em-fall 2.8s cubic-bezier(.2,.6,.4,1) both}
@keyframes em-fall{0%{transform:translate(0,0) rotate(0);opacity:1}100%{transform:translate(var(--dx),var(--dy)) rotate(var(--r));opacity:0}}
.nowbar{animation:em-breathe 2.4s ease-in-out infinite}
.pk{transform-box:fill-box;transform-origin:center;animation:em-pk 2.8s ease-in-out infinite}
@keyframes em-pk{0%,100%{transform:scale(1);opacity:.18}50%{transform:scale(1.7);opacity:.38}}
.avg{animation:em-avg 4s ease-in-out infinite}
@keyframes em-avg{0%,100%{opacity:.55}50%{opacity:.9}}
.ana{pointer-events:none}
.kpts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:6px;margin:0 0 8px}
.kpt{padding:6px 9px 6px;border-radius:12px;background:var(--em-surface);border:1px solid var(--em-line);min-width:0}
.kpt .n{font-size:10.5px;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpt .row{display:flex;align-items:center;justify-content:space-between;gap:6px}
.kpt b{font-size:16px;font-weight:600;color:var(--c);white-space:nowrap;font-variant-numeric:tabular-nums}
.kpt .d{font-size:10.5px;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lgx i.gh{background:none!important;border:1.2px dashed var(--em-fg);opacity:.7;box-sizing:border-box}
#cur{transition:transform .07s linear}
.tip{transition:opacity .1s,left .08s ease-out}
.legend button i.on{animation:em-dotp 1.6s ease-out infinite}
@keyframes em-dotp{0%{box-shadow:0 0 0 0 rgba(255,255,255,.55)}100%{box-shadow:0 0 0 7px rgba(255,255,255,0)}}
.kpi{position:relative}
.legend .lgx{display:inline-flex;align-items:center;gap:5px;padding:2px 8px 2px 7px;border-radius:999px;font-size:11px;background:var(--em-surface);border:1px solid var(--em-line)}
.legend .lgx i{width:9px;height:9px;border-radius:3px}
.fx{pointer-events:none}
.pfx{transform-box:fill-box;transform-origin:center;opacity:0;animation:em-rise linear infinite;will-change:transform,opacity}
.bub{fill-opacity:.6;stroke:#fff;stroke-opacity:.35;stroke-width:.6}
@keyframes em-rise{0%{transform:translate(0,0) scale(.5);opacity:0}15%{opacity:var(--o)}65%{opacity:calc(var(--o) * .75)}100%{transform:translate(var(--dx),var(--rise)) scale(1);opacity:0}}
.skel{border-radius:12px;background:linear-gradient(90deg,var(--em-surface),color-mix(in srgb,var(--em-fg) 9%,transparent),var(--em-surface));background-size:200% 100%;animation:sk 1.4s infinite}
@keyframes sk{from{background-position:200% 0}to{background-position:-200% 0}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
`;

class EmChartCard extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: 'open' }); this._hidden = new Set(); this._zoom = null; this._pan = 0;
    this.shadowRoot.addEventListener('click', (ev) => {
      const el = ev.composedPath().find((n) => n.dataset && (n.dataset.z !== undefined || n.dataset.s !== undefined || n.dataset.pan !== undefined || n.dataset.ke !== undefined));
      if (!el) return;
      if (el.dataset.z !== undefined) { this._zoom = Number(el.dataset.z) || null; this._pan = 0; this._draw(); }
      else if (el.dataset.s !== undefined) { const i = Number(el.dataset.s); if (this._hidden.has(i)) this._hidden.delete(i); else this._hidden.add(i); this._draw(); }
      else if (el.dataset.pan !== undefined) { this._pan += Number(el.dataset.pan) * this._zoom * 0.5; this._draw(); }
      else if (el.dataset.ke) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: el.dataset.ke }, bubbles: true, composed: true }));
    });
  }
  static getStubConfig() { return { graph_span: '24h', series: [{ entity: 'sun.sun', data_generator: 'return [];' }] }; }
  setConfig(c) {
    // a history-graph style config (entities, hours_to_show) becomes series once hass is there (units, names)
    if (c && !Array.isArray(c.series) && Array.isArray(c.entities)) { this._histCfg = c; if (this._h) this._fromHistory(); return; }
    if (!c || !Array.isArray(c.series)) throw new Error('series missing');
    const all = c.all_series_config || {};
    const series = c.series.map((s, i) => merge(all, s || {})).map((s, i) => Object.assign({ color: PALETTE[i % PALETTE.length] }, s));
    // a series on a hidden 0..1 axis is an on/off state (e.g. planned charging): shown as On/Off, not 1/0;
    // boolean: true / false on a series overrides the detection
    const yax = Array.isArray(c.yaxis) ? c.yaxis : [];
    series.forEach((s) => {
      const a = yax.find((y) => y && y.id !== undefined && y.id === s.yaxis_id) || yax[0];
      s._bool = s.boolean === true || (s.boolean !== false && !!a && a.show === false && a.min !== undefined && a.max !== undefined && Number(a.min) === 0 && Number(a.max) === 1);
    });
    this._cfg = Object.assign({}, c, { series, apex: c.apex_config || {} });
    this._hasXf = !!(((c.apex_config || {}).xaxis || {}).labels || {}).formatter;
    this._xfNow = /Date\.now/.test(String(((((c.apex_config || {}).xaxis || {}).labels || {}).formatter) || ''));
    this._hidden = new Set(series.map((s, i) => ((s.show || {}).hidden_by_default ? i : -1)).filter((i) => i >= 0));
    // zoom tabs without a brush: every chart with a time axis over 30 hours (zoom: false turns them off, zoom: true forces
    // them, a heatmap has none); it opens on "All" and a zoomed view is centred on now, clamped to the chart's span, so a
    // history ends at now and a plan starts there
    const xa0 = (c.apex_config || {}).xaxis || {}, gs0 = parseDur(c.graph_span) || DAY;
    const heat0 = !!c.analysis && series.length >= 2 && series.every((s) => /\bd\.d[1-7]\b/.test(s.data_generator || ''));
    this._autoZoom = !(c.experimental && c.experimental.brush) && c.zoom !== false && (c.zoom === true || (!(xa0.labels || {}).formatter && !xa0.tickAmount && !heat0 && gs0 > 30 * H));
    const sel = parseDur((c.brush || {}).selection_span), gs = parseDur(c.graph_span) || DAY;
    this._zoom = c.experimental && c.experimental.brush && sel && sel < gs - H ? sel : null;
    this._pan = 0; this._data = null; this._gen = 0;
    if (this._h) this._regen();
  }
  /* A history-graph style config as chart series: the card's own options (analysis, effects, live, zoom, look) carry over. */
  _fromHistory() {
    const o = this._histCfg; this._histCfg = null;
    const keep = {};
    for (const k of ['analysis', 'appearance', 'effects', 'effects_off', 'live', 'zoom', 'plan_boxes']) if (o[k] !== undefined) keep[k] = o[k];
    this.setConfig(historyToChart(o, this._h, keep));
  }
  set hass(h) {
    const p = this._h; this._h = h;
    if (this._histCfg) { this._fromHistory(); return; }
    if (!this._cfg) return;
    const dark = !!(h.themes && h.themes.darkMode);
    const ents = this._cfg.series.map((s) => s.entity).filter(Boolean);
    const changed = !p || !this._data || ents.some((e) => p.states[e] !== h.states[e]);
    // the live values of the "you are here" markers only redraw; they do not rerun the generators
    const live = !changed && !!p && this._liveIds().some((e) => p.states[e] !== h.states[e]);
    // an x formatter that reads the clock (x = now + ...) needs the generators rerun, so the marker and the axis agree
    if (changed || (live && this._xfNow)) this._regen();
    else if (dark !== this._dark || live) { this._dark = dark; this._draw(); }
  }
  connectedCallback() {
    this._ro = this._ro || new ResizeObserver(() => { const w = this.clientWidth; if (w && Math.abs(w - (this._w || 0)) > 2) { this._w = w; this._draw(); } });
    this._ro.observe(this);
    this._tick = setInterval(() => this._draw(), 60000);
    if (!this._onCur) this._onCur = (ev) => this._remoteCursor(ev.detail);
    if (typeof window.addEventListener === 'function') window.addEventListener('em-cursor', this._onCur);
  }
  disconnectedCallback() {
    if (this._ro) this._ro.disconnect(); clearInterval(this._tick);
    if (this._onCur && typeof window.removeEventListener === 'function') window.removeEventListener('em-cursor', this._onCur);
  }
  /* The synced cursor: a chart with a time axis tells the others where the pointer is; they show the line, no tooltip. */
  _sendCursor(t) {
    if (!this._timeAxis || !fxOn(this._cfg, 'sync') || typeof window.dispatchEvent !== 'function') return;
    window.dispatchEvent(new CustomEvent('em-cursor', { detail: { t, src: this } }));
  }
  _remoteCursor(dt) {
    const { t, src } = dt || {};
    if (src === this || this._hover || !this._timeAxis || !fxOn(this._cfg, 'sync')) return;
    const plot = this.shadowRoot.querySelector('.plot'), k = plot && plot._emK, cur = this.shadowRoot.querySelector('#cur');
    if (!k || !cur) return;
    if (t === null || t === undefined || t < k.vs || t > k.ve) { cur.style.opacity = 0; return; }
    cur.setAttribute('transform', `translate(${k.X(t).toFixed(1)},0)`); cur.style.opacity = 0.5;
  }
  getCardSize() { return Math.ceil(this._height() / 50) + 2; }
  getGridOptions() { return { columns: 12, min_columns: 6, rows: 'auto' }; }
  _liveIds() {
    const c = this._cfg; if (!c || !c.analysis || !this._hasXf) return [];
    // only the entity this chart's marker reads (set when the marker is drawn)
    return this._liveWatch || [];
  }
  get _t() { const l = this._lang.slice(0, 2); return TXT[l] || TXT.en; }
  get _lang() { const h = this._h || {}; return (h.locale && h.locale.language) || h.language || 'da'; }
  _height() { const v = parseFloat(((this._cfg.apex.chart || {}).height)); return isFinite(v) ? Math.max(80, v) : 300; }
  _window() {
    const c = this._cfg, gs = parseDur(c.graph_span) || DAY, sp = c.span || {}, off = parseDur(sp.offset) || 0, now = Date.now();
    if (sp.start) { const s = startOf(now, sp.start) + off; return [s, s + gs]; }
    if (sp.end) { const e = addUnit(startOf(now, sp.end), sp.end, 1) + off; return [e - gs, e]; }
    return [now + off - gs, now + off];
  }
  async _regen() {
    const gen = ++this._gen, h = this._h, c = this._cfg;
    const [start, end] = this._window();
    const histIds = c.series.filter((s) => s.history && s.entity && typeof s.data_generator !== 'string').map((s) => s.entity);
    let hist = {};
    if (histIds.length && h.callWS) {
      const key = histIds.join(',');
      if (!this._hist || this._hist.key !== key || Date.now() - this._hist.at > 5 * 6e4) {
        try {
          const r = await h.callWS({ type: 'history/history_during_period', start_time: new Date(start).toISOString(), end_time: new Date(end).toISOString(), entity_ids: histIds, minimal_response: true, no_attributes: true, significant_changes_only: false });
          this._hist = { key, at: Date.now(), r };
        } catch (e) { console.warn('em-chart history', e); }
      }
      hist = (this._hist && this._hist.r) || {};
    }
    const out = await Promise.all(c.series.map(async (s, i) => {
      let raw = [], err = null;
      try {
        if (typeof s.data_generator === 'string') {
          const ent = h.states[s.entity] || { entity_id: s.entity, state: null, attributes: {} };
          raw = (await generator(s.data_generator).call(this, ent, new Date(start), new Date(end), h, undefined)) || [];
        } else if (Array.isArray(s.data)) raw = s.data;
        else if (s.history) {
          raw = (hist[s.entity] || []).map((p) => [(p.lc !== undefined ? p.lc : p.lu) * 1000, p.s === undefined ? null : Number(p.s)]);
          const cur = h.states[s.entity]; if (cur && isFinite(Number(cur.state))) raw.push([Date.now(), Number(cur.state)]);
        }
        else { const st = h.states[s.entity]; const v = st ? Number(s.attribute ? st.attributes[s.attribute] : st.state) : NaN; raw = isFinite(v) ? [[Date.now(), v]] : []; }
      } catch (e) { err = e; console.warn(`em-chart: ${s.name || s.entity}`, e); }
      return { s, i, pts: this._norm(raw, s, start, end), err };
    }));
    if (gen !== this._gen) return;
    // span.trim_to (an axis id, or true for every series): when that data starts after the span's start (prices without the
    // past hours of today), the chart starts at its first point instead of an empty stretch
    let first = start;
    const trim = (c.span || {}).trim_to;
    if (trim) {
      const main = ((c.yaxis || [])[0] || {}).id;
      let t0 = Infinity;
      for (const d of out) if (trim === true || (d.s.yaxis_id || main) === trim) for (const p of d.pts) if (p[1] !== null && p[0] < t0) t0 = p[0];
      if (t0 > start && t0 < end) first = t0;
    }
    this._data = out; this._win = [first, end]; this._updated = Date.now();
    // the smallest step between two points, for the zoom tabs
    let dmin = Infinity;
    for (const d of out) for (let i = 1; i < d.pts.length; i++) { const g = d.pts[i][0] - d.pts[i - 1][0]; if (g > 0 && g < dmin) dmin = g; }
    this._dmin = isFinite(dmin) ? dmin : 0;
    this._dark = !!(h.themes && h.themes.darkMode);
    this._draw();
  }
  _norm(raw, s, start, end) {
    let pts = [];
    for (const p of Array.isArray(raw) ? raw : []) {
      let x, y;
      if (Array.isArray(p)) { x = p[0]; y = p[1]; } else if (p && typeof p === 'object') { x = p.x; y = p.y; } else continue;
      const t = pt(x); if (!isFinite(t)) continue;
      const v = y === null || y === undefined || y === '' ? null : Number(y);
      pts.push([t, v !== null && isFinite(v) ? v : null]);
    }
    pts.sort((a, b) => a[0] - b[0]);
    const g = s.group_by;
    if (g && g.duration && g.func && g.func !== 'raw') {
      const dur = parseDur(g.duration) || H, b = new Map();
      for (const [t, v] of pts) { const k = start + Math.floor((t - start) / dur) * dur; if (!b.has(k)) b.set(k, []); if (v !== null) b.get(k).push(v); }
      let last = null; const res = [];
      for (const k of [...b.keys()].sort((x, y) => x - y)) {
        const a = b.get(k); let v = null;
        if (a.length) {
          const sum = a.reduce((x, y) => x + y, 0);
          v = { avg: sum / a.length, sum, min: Math.min(...a), max: Math.max(...a), first: a[0], last: a[a.length - 1], delta: a[a.length - 1] - a[0], diff: a[a.length - 1] - a[0],
            median: [...a].sort((x, y) => x - y)[Math.floor(a.length / 2)] }[g.func];
          if (v === undefined) v = a[a.length - 1];
        } else v = g.fill === 'zero' ? 0 : g.fill === 'null' ? null : last;
        if (v !== null) last = v;
        res.push([k, v]);
      }
      pts = res;
    }
    if (s.invert) pts = pts.map(([t, v]) => [t, v === null ? null : -v]);
    const ext = s.extend_to === undefined ? 'end' : s.extend_to;
    if (ext && (s.type || 'line') !== 'column' && pts.length) {
      const target = ext === 'now' ? Date.now() : end, last = pts[pts.length - 1];
      if (last[0] < target && last[1] !== null) pts.push([target, last[1]]);
    }
    return pts;
  }
  _fmt(v, d) { if (v === null || v === undefined || !isFinite(v)) return '–'; return Number(v).toLocaleString(this._lang, { minimumFractionDigits: d, maximumFractionDigits: d }); }
  _val(s, v) { if (v === null || v === undefined || !isFinite(v)) return '–'; if (s._bool) return v >= 0.5 ? this._t.on : this._t.off; const d = s.float_precision === undefined ? 1 : s.float_precision, u = s.unit || ''; return `${this._fmt(v, d)}${u ? (u.startsWith(' ') ? u : ` ${u}`) : ''}`; }
  _color(c) { if (!c) return 'var(--em-fg)'; const l = String(c).toLowerCase(); return l === 'white' || l === '#fff' || l === '#ffffff' ? 'var(--em-fg)' : l === 'black' || l === '#000' || l === '#000000' ? 'var(--em-fg)' : String(c); }
  _lastValue(pts) { const now = Date.now(); let v = null; for (const p of pts) { if (p[0] > now && v !== null) break; if (p[1] !== null) v = p[1]; } return v; }

  _draw() {
    const c = this._cfg; if (!c || !this._h) return;
    const ap = ['glass', 'night'].includes(c.appearance) ? c.appearance : 'auto';
    const hd = c.header || {}, ax = c.apex, T = this._t, lang = this._lang;
    const fxk = (k) => fxOn(c, k);
    const W = Math.max(240, (this._w || this.clientWidth || 360) - 32), HT = this._height();
    const integ = findIntegration(this._h, c.series.map((s) => s.entity).filter(Boolean), c);
    const showHeader = hd.show !== false && (hd.title || hd.show_states || this._zoom !== null || (c.experimental || {}).brush || this._autoZoom);
    let top = '';
    if (showHeader) {
      const gs = parseDur(c.graph_span) || DAY;
      let zoomHtml = '';
      if ((c.experimental || {}).brush || this._autoZoom) {
        // only intervals at least three data steps wide (a monthly chart gets no 7-day tab), and none without data
        const opts = zoomOpts(gs, lang).filter(([d]) => this._data && this._dmin > 0 && d >= 3 * this._dmin);
        if (opts.length || this._zoom) zoomHtml = `<div class="seg" role="group">${opts.map(([d, l]) => `<button data-z="${d}" aria-pressed="${this._zoom === d}">${l}</button>`).join('')}<button data-z="0" aria-pressed="${this._zoom === null}">${T.all}</button></div>`;
      }
      top = `<div class="hd"><div class="tt">${esc(hd.title || '')}</div><div class="hr">${integ ? `<div class="lbl">${esc(integ.label)}</div>` : ''}${zoomHtml}</div></div>`;
    }
    if (!this._data) {
      renderInto(this.shadowRoot, `<style>${CSS}</style><ha-card class="ap-${ap}">${top}<div class="plot skel" style="height:${HT}px"></div></ha-card>`);
      return;
    }
    const data = this._data, now = Date.now();
    // header states
    let states = '';
    if (showHeader && hd.show_states) {
      states = `<div class="states">${data.filter((d) => (d.s.show || {}).in_header !== false).map((d) => {
        const v = this._lastValue(d.pts), col = hd.colorize_states ? this._color(d.s.color) : '';
        const [num, ...unit] = this._val(d.s, v).split(' ');
        return `<div class="st"><div class="v"${col ? ` style="color:${col}"` : ''}>${num}<small>${esc(unit.join(' '))}</small></div><div class="n">${esc(d.s.name || d.s.entity || '')}</div></div>`;
      }).join('')}</div>`;
    }
    // view window
    const [ws, we] = this._win;
    let vs = ws, ve = we;
    if (this._zoom) {
      // a tab zoom is centred on now and clamped to the span (a history that ended a moment ago ends at its end);
      // the price chart's brush starts two hours before now
      const anchor = this._autoZoom ? now - this._zoom / 2 : now > ws && now < we ? Math.max(ws, now - 2 * H) : ws;
      vs = Math.min(Math.max(ws, anchor + this._pan), we - this._zoom); ve = vs + this._zoom;
    }
    const vis = data.filter((d) => !this._hidden.has(d.i) && (d.s.show || {}).in_chart !== false);
    const typeOf = (d) => d.s.type || 'line';
    // forecast error (analysis): the forecasts 1-7 days ahead as a heatmap, a row per forecast and a cell per day, coloured
    // by the size of the error in one neutral hue (above or below is not better or worse); the tooltip lists every row
    const heatS = c.analysis && fxk('heatmap') ? vis.filter((d) => typeOf(d) === 'line' && /\bd\.d[1-7]\b/.test(d.s.data_generator || '')) : [];
    const heat = heatS.length >= 2 && heatS.length === vis.length;
    const heatSet = new Set(heat ? heatS.map((d) => d.i) : []);
    // stacking (columns and areas, like apexcharts with chart.stacked)
    const stack = {};
    if (c.stacked) {
      const acc = { column: new Map(), area: new Map() };
      for (const d of vis) {
        const ty = typeOf(d); if (!acc[ty]) continue;
        stack[d.i] = d.pts.map(([t, v]) => {
          const m = acc[ty]; const cur = m.get(t) || [0, 0];
          if (v === null) return [t, null, 0, 0];
          const lo = v >= 0 ? cur[0] : cur[1], hi = lo + v;
          if (v >= 0) cur[0] = hi; else cur[1] = hi; m.set(t, cur);
          return [t, v, lo, hi];
        });
      }
    }
    // y axes
    const yconf = Array.isArray(c.yaxis) && c.yaxis.length ? c.yaxis : [{}];
    const axes = yconf.map((y, k) => ({ y, k, id: y.id, vals: [], used: false, hasBase: false }));
    const axisOf = (s) => axes.find((a) => a.id !== undefined && a.id === s.yaxis_id) || axes[0];
    for (const d of vis) {
      const a = axisOf(d.s); a.used = true;
      const ty = typeOf(d); if (ty !== 'line') a.hasBase = true;
      const arr = stack[d.i] || d.pts;
      for (const p of arr) { if (p[0] < vs || p[0] > ve || p[1] === null) continue; if (stack[d.i]) a.vals.push(p[2], p[3]); else a.vals.push(p[1]); }
    }
    // last year's columns (analysis, monthly columns): their outlines must fit the axis too
    if (c.analysis && fxk('ghost')) {
      const byAxis = new Map();
      for (const d of vis.filter((x) => typeOf(x) === 'column')) { const a = axisOf(d.s); if (!byAxis.has(a)) byAxis.set(a, []); byAxis.get(a).push(d); }
      for (const [a, ds] of byAxis) {
        const ts = [...new Set(ds.flatMap((d) => d.pts.filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve).map((p) => p[0])))].sort((p, q) => p - q);
        const gaps = ts.slice(1).map((t, i) => t - ts[i]);
        if (!gaps.length || Math.min(...gaps) < 20 * DAY) continue;
        for (const t of ts) {
          const dt = new Date(t), m = dt.getMonth(), y = dt.getFullYear() - 1;
          const ago = (d) => { const p = d.pts.find((q) => { const e = new Date(q[0]); return q[1] !== null && e.getMonth() === m && e.getFullYear() === y; }); return p ? p[1] : null; };
          if (c.stacked) { let s = 0, any = false; for (const d of ds) { const v = ago(d); if (v !== null) { any = true; if (v > 0) s += v; } } if (any) a.vals.push(s); }
          else for (const d of ds) { const v = ago(d); if (v !== null) a.vals.push(v); }
        }
      }
    }
    const bound = (v) => { if (v === undefined || v === null || v === 'auto' || v === '') return { v: null }; if (typeof v === 'number') return { v, hard: true }; const s = String(v).trim(); if (s.startsWith('~')) return { v: Number(s.slice(1)), soft: true }; const n = Number(s); return isFinite(n) ? { v: n, hard: true } : { v: null }; };
    for (const a of axes) {
      let lo = a.vals.length ? Math.min(...a.vals) : 0, hi = a.vals.length ? Math.max(...a.vals) : 1;
      if (a.hasBase) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
      const bmin = bound(a.y.min), bmax = bound(a.y.max);
      if (bmin.hard) lo = bmin.v; else if (bmin.soft) lo = Math.min(lo, bmin.v);
      if (bmax.hard) hi = bmax.v; else if (bmax.soft) hi = Math.max(hi, bmax.v);
      if (hi === lo) { hi = lo + (Math.abs(lo) || 1) * 0.5; if (!bmin.hard) lo -= (Math.abs(lo) || 1) * 0.5; }
      const tickN = Number(((a.y.apex_config || {}).tickAmount)) || 4;
      const step = niceStep(hi - lo, tickN);
      // the epsilon keeps an exact multiple (e.g. 0) where it is instead of rounding it down one step
      // below zero the axis stops at the next quarter step (e.g. -0,5 instead of -2)
      const sub = step / 4;
      if (!bmin.hard) lo = lo < 0 ? Math.floor(lo / sub + 1e-9) * sub : Math.floor(lo / step + 1e-9) * step;
      if (!bmax.hard) hi = Math.ceil(hi / step + (a.vals.length && !bmax.soft ? 0.04 : 0) - 1e-9) * step;
      a.lo = lo; a.hi = hi;
      a.ticks = [];
      if ((a.y.apex_config || {}).tickAmount || (bmin.hard && bmax.hard && (hi - lo) / step > 8)) { for (let i = 0; i <= tickN; i++) a.ticks.push(lo + ((hi - lo) * i) / tickN); }
      else {
        for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + 1e-9; v += step) a.ticks.push(v);
        if (lo < 0 && a.ticks.length && a.ticks[0] - lo > 1e-9) a.ticks.unshift(lo);
      }
      const dec = a.y.decimals !== undefined ? a.y.decimals : step < 1 ? Math.min(3, Math.ceil(-Math.log10(step))) : 0;
      const decOf = (x) => { for (let d = 0; d < 3; d++) if (Math.abs(x * 10 ** d - Math.round(x * 10 ** d)) < 1e-9) return d; return 3; };
      const onStep = (v) => Math.abs(v / step - Math.round(v / step)) < 1e-6;
      a.label = (v) => this._fmt(Math.abs(v) < 1e-9 ? 0 : v, onStep(v) ? dec : Math.max(dec, decOf(v)));
      a.show = a.used && a.y.show !== false;
      a.title = ((a.y.apex_config || {}).title || {}).text || '';
      // the title's colour (apexcharts' title.style.color), e.g. the colour of the axis' series; only a plain colour value
      const tc = ((((a.y.apex_config || {}).title || {}).style) || {}).color;
      a.titleColor = typeof tc === 'string' && /^[#\w(),.%\s-]+$/.test(tc) ? tc : '';
      a.w = a.show ? Math.max(...a.ticks.map((v) => a.label(v).length)) * 6.3 + 10 : 0;
    }
    // a secondary axis that starts at 0 shares the zero line of the main axis (e.g. the solar kWh on the price axis)
    const main = axes.find((a) => a.show && a.lo < 0 && a.hi > 0);
    if (main) for (const a of axes) {
      if (a === main || !a.show || a.lo !== 0 || a.hi <= 0) continue;
      a.lo = -a.hi * (-main.lo / main.hi);
      a.ticks = a.ticks.filter((v) => v >= -1e-9);
    }
    if (heat) for (const a of axes) { a.show = false; a.w = 0; }
    const left = axes.filter((a) => a.show && !a.y.opposite), right = axes.filter((a) => a.show && a.y.opposite);
    const hasTitle = axes.some((a) => a.show && a.title);
    const x0 = heat ? Math.min(130, Math.max(...heatS.map((d) => String(d.s.name || '').length)) * 6 + 12) : Math.max(6, left.reduce((s, a) => s + a.w, 0)), x1 = W - Math.max(8, right.reduce((s, a) => s + a.w, 0));
    const y0 = hasTitle ? 22 : 8, y1 = HT - 24, PW = x1 - x0, PH = y1 - y0;
    const X = (t) => x0 + ((t - vs) / (ve - vs)) * PW;
    for (const a of axes) a.Y = (v) => y1 - ((Math.max(a.lo, Math.min(a.hi, v)) - a.lo) / (a.hi - a.lo || 1)) * PH;
    const fake = { w: { globals: { minX: ws, maxX: we, seriesNames: data.map((d) => d.s.name), colors: data.map((d) => d.s.color) } } };
    let g = '';
    // grid + y labels
    const gridAxis = left[0] || right[0] || axes[0];
    if (gridAxis && !heat) for (const v of gridAxis.ticks) { const y = gridAxis.Y(v); g += `<line x1="${x0}" x2="${x1}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}" class="grid"${Math.abs(v) < 1e-9 ? ' style="stroke:color-mix(in srgb,var(--em-fg) 22%,transparent)"' : ''}/>`; }
    let off = 0;
    for (const a of left) { off += a.w; for (const v of a.ticks) g += `<text x="${(off - 6).toFixed(1)}" y="${(a.Y(v) + 3.5).toFixed(1)}" class="ax" text-anchor="end">${esc(a.label(v))}</text>`; if (a.title) g += `<text x="${(off - a.w + 2).toFixed(1)}" y="12" class="axt"${a.titleColor ? ` style="fill:${a.titleColor}"` : ''}>${esc(a.title)}</text>`; }
    off = x1;
    for (const a of right) { for (const v of a.ticks) g += `<text x="${(off + 6).toFixed(1)}" y="${(a.Y(v) + 3.5).toFixed(1)}" class="ax">${esc(a.label(v))}</text>`; if (a.title) g += `<text x="${(off + a.w - 2).toFixed(1)}" y="12" class="axt" text-anchor="end"${a.titleColor ? ` style="fill:${a.titleColor}"` : ''}>${esc(a.title)}</text>`; off += a.w; }
    // x axis ticks
    const xl = (ax.xaxis || {}).labels || {}, xf = evalFn(xl.formatter), span = ve - vs;
    const ticks = [];
    const tickAmount = Number((ax.xaxis || {}).tickAmount);
    let fmt = xl.format;
    if (tickAmount > 0) { for (let i = 0; i <= tickAmount; i++) ticks.push(vs + (span * i) / tickAmount); }
    else {
      const maxLabels = Math.max(2, Math.floor(PW / 58));
      const cands = [[H, 'hour'], [2 * H, 'hour'], [3 * H, 'hour'], [6 * H, 'hour'], [12 * H, 'hour'], [DAY, 'day'], [2 * DAY, 'day'], [7 * DAY, 'day'], [14 * DAY, 'day'], [30 * DAY, 'month'], [91 * DAY, 'month'], [182 * DAY, 'month'], [365 * DAY, 'year']];
      const [stp, unit] = cands.find(([d]) => span / d <= maxLabels) || cands[cands.length - 1];
      if (unit === 'month' || unit === 'year') {
        const months = unit === 'year' ? 12 : Math.round(stp / (30 * DAY));
        let t = startOf(vs, 'month'); if (t < vs) t = addUnit(t, 'month', 1);
        while ((new Date(t).getMonth()) % months && t < ve) t = addUnit(t, 'month', 1);
        for (; t <= ve; t = addUnit(t, 'month', months)) ticks.push(t);
        fmt = fmt || (span > 300 * DAY ? 'MMM yy' : 'MMM');
      } else if (unit === 'day') {
        const n = Math.round(stp / DAY); let t = startOf(vs, 'day'); if (t < vs) t = addUnit(t, 'day', 1);
        for (let i = 0; t <= ve; t = addUnit(t, 'day', 1), i++) if (n === 1 || i % n === 0) ticks.push(t);
        fmt = fmt || (n >= 7 ? 'd/M' : 'ddd d/M');
      } else {
        const n = Math.round(stp / H); let t = startOf(vs, 'hour'); if (t < vs) t += H;
        for (; t <= ve; t += H) if (new Date(t).getHours() % n === 0) ticks.push(t);
        fmt = fmt || 'HH:mm';
      }
    }
    let lastX = -1e9;
    for (const t of ticks) {
      const x = X(t);
      let lab = xf ? xf(t, t, fake) : fmt ? fmtDate(t, fmt, lang) : fmtDate(t, 'HH:mm', lang);
      if (!xf && !xl.format && !tickAmount && fmt === 'HH:mm' && new Date(t).getHours() === 0) lab = fmtDate(t, 'ddd', lang);
      if (lab === undefined || lab === null || lab === '') continue;
      if (x - lastX < String(lab).length * 6 + 8 || x < x0 - 2 || x > x1 + 2) continue;
      g += `<text x="${x.toFixed(1)}" y="${HT - 7}" class="ax" text-anchor="middle">${esc(lab)}</text>`; lastX = x;
    }
    if (span <= 10 * DAY && !tickAmount && !xf) {
      for (let t = startOf(vs, 'day') + DAY; t < ve; t = addUnit(t, 'day', 1)) if (t > vs) g += `<line x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${y0}" y2="${y1}" class="sep"/>`;
    }
    // night (hour charts, by the sun's setting and rising) and weekend (day charts): a faint shade behind the series
    let shade = '';
    if (fxk('shade') && !xf && !tickAmount && !heat) {
      const band = (a, b) => { const xa = X(Math.max(vs, a)), xb = X(Math.min(ve, b)); if (xb - xa > 0.5) shade += `<rect class="shade" x="${xa.toFixed(1)}" y="${y0}" width="${(xb - xa).toFixed(1)}" height="${PH}" style="fill:var(--em-fg)" fill-opacity=".045"/>`; };
      if (span <= 4 * DAY) {
        const sun = (this._h.states['sun.sun'] || {}).attributes || {};
        const hm = (v, def) => { const t = pt(v); if (!isFinite(t)) return def; const dt = new Date(t); return [dt.getHours(), dt.getMinutes()]; };
        const set = hm(sun.next_setting, [22, 0]), rise = hm(sun.next_rising, [6, 0]);
        for (let d = addUnit(startOf(vs, 'day'), 'day', -1); d < ve; d = addUnit(d, 'day', 1)) {
          const a = new Date(d); a.setHours(set[0], set[1], 0, 0);
          const b = new Date(addUnit(d, 'day', 1)); b.setHours(rise[0], rise[1], 0, 0);
          if (a.getTime() < b.getTime()) band(a.getTime(), b.getTime());
        }
      } else if (span <= 92 * DAY) {
        for (let d = addUnit(startOf(vs, 'day'), 'day', -1); d < ve; d = addUnit(d, 'day', 1)) if (new Date(d).getDay() === 6) band(d, addUnit(d, 'day', 2));
      }
    }
    // the synced cursor only joins charts with a time axis
    this._timeAxis = !xf && !tickAmount;
    // series
    const defs = [];
    const curveOf = (d) => { const sc = (ax.stroke || {}).curve; return d.s.curve || (Array.isArray(sc) ? sc[d.i] : sc) || 'smooth'; };
    const swOf = (d) => { const w = (ax.stroke || {}).width; return d.s.stroke_width !== undefined ? d.s.stroke_width : Array.isArray(w) ? w[d.i] : w !== undefined ? w : (typeOf(d) === 'area' ? 2 : 2.5); };
    const dashOf = (d) => { const da = (ax.stroke || {}).dashArray; return d.s.stroke_dash !== undefined ? d.s.stroke_dash : Array.isArray(da) ? da[d.i] : da || 0; };
    const fillGrad = (ax.fill || {}).type === 'gradient' && (((ax.fill || {}).gradient || {}).colorStops || [])[0];
    const inView = (pts) => { const a = Math.max(0, lowerBound(pts, vs) - 1), b = Math.min(pts.length, lowerBound(pts, ve) + 1); return pts.slice(a, b); };
    const clip = `clip-path="url(#clip)"`;
    let areas = '', cols = '', lines = '', marks = '', fx = '';
    // rising particles: glowing sparks above the dearest bars, bubbles inside the cheapest bars (price colours only)
    const particle = (x, y, r, col, rise, dx, dur, phase, op, cls) => `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r.toFixed(2)}" class="pfx${cls ? ` ${cls}` : ''}" style="fill:${col};--rise:${rise.toFixed(0)}px;--dx:${dx.toFixed(1)}px;--o:${op.toFixed(2)};animation-duration:${dur.toFixed(2)}s;animation-delay:-${(phase * dur).toFixed(2)}s"/>`;
    let nHot = 0, nCold = 0;
    // the stretches of the plan curve that the sun charges (SPEC.solarRanges)
    let solarRanges = [], solarSeries = null;
    // columns: shared slot width
    const colSeries = vis.filter((d) => typeOf(d) === 'column');
    const thrAxes = new Set(colSeries.filter((d) => Array.isArray(d.s.color_threshold) && d.s.color_threshold.length).map((d) => axisOf(d.s)));
    let slot = PW / 12, slotT = 0;
    if (colSeries.length) {
      const xs = [...new Set(colSeries.flatMap((d) => d.pts.map((p) => p[0])))].sort((a, b) => a - b);
      let dmin = Infinity; for (let i = 1; i < xs.length; i++) if (xs[i] - xs[i - 1] > 0) dmin = Math.min(dmin, xs[i] - xs[i - 1]);
      if (isFinite(dmin)) { slot = (dmin / span) * PW; slotT = dmin; }
    }
    const nGroup = c.stacked ? 1 : Math.max(1, colSeries.length);
    const colW = Math.max(0.6, (slot * 0.72) / nGroup);
    const labelsOn = (ax.dataLabels || {}).enabled === true;
    const msize = (ax.markers || {}).size;
    const firstDraw = !this._revealed;
    // price spotlights: the cheapest and the dearest 3 hours ahead get a breathing band and a label
    let spots = '', spotLabels = '', confetti = '';
    const pcol = fxk('spotlight') ? colSeries.find((d) => Array.isArray(d.s.color_threshold) && d.s.color_threshold.length) : null;
    if (pcol) {
      const pts = pcol.pts.filter((p) => p[1] !== null);
      let stp = Infinity; for (let i = 1; i < pts.length; i++) { const dd = pts[i][0] - pts[i - 1][0]; if (dd > 0 && dd < stp) stp = dd; }
      if (isFinite(stp)) {
        const kk = Math.max(1, Math.round((3 * H) / stp)), ahead = pts.filter((p) => p[0] + stp > now && p[0] >= vs && p[0] < ve);
        let cheap = null, dear = null;
        for (let i = 0; i + kk <= ahead.length; i++) {
          if (ahead[i + kk - 1][0] - ahead[i][0] !== (kk - 1) * stp) continue;
          const m = ahead.slice(i, i + kk).reduce((s, p) => s + p[1], 0) / kk;
          if (!cheap || m < cheap.m) cheap = { s: ahead[i][0], m };
          if (!dear || m > dear.m) dear = { s: ahead[i][0], m };
        }
        const L = SPOT_TXT[lang.slice(0, 2)] || SPOT_TXT.en;
        const band = (w, colr, cls, lab, fg) => {
          const xa = X(w.s - stp / 2), xb = X(w.s + (kk - 0.5) * stp);
          spots += `<rect class="${cls}" x="${xa.toFixed(1)}" y="${y0}" width="${Math.max(2, xb - xa).toFixed(1)}" height="${PH}" rx="6" style="fill:${colr}" fill-opacity=".14"/>`;
          const lw = lab.length * 6.4 + 14, xm = Math.max(x0 + lw / 2, Math.min(x1 - lw / 2, (xa + xb) / 2));
          spotLabels += `<rect x="${(xm - lw / 2).toFixed(1)}" y="${y0 + 2}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:${colr}"/><text x="${xm.toFixed(1)}" y="${y0 + 12.5}" text-anchor="middle" style="fill:${fg};font-size:9.5px;font-weight:800;letter-spacing:1px">${esc(lab)}</text>`;
        };
        if (cheap && dear && dear.s !== cheap.s && dear.m > cheap.m) { band(cheap, '#2ee6c8', 'spot', L[0], '#04332c'); band(dear, '#ff453a', 'haze', L[1], '#fff'); }
      }
    }
    // price forecast (analysis): the forecasts made 1-7 days ahead are one band from the lowest to the highest (a fan)
    // instead of seven lines; the tooltip still lists every forecast. With fewer than two visible: the plain lines.
    let fanSet = new Set();
    if (c.analysis && fxk('fan')) {
      const fs = vis.filter((d) => typeOf(d) === 'line' && /\bh\.d[1-7]\b/.test(d.s.data_generator || ''));
      if (fs.length >= 2) {
        fanSet = new Set(fs.map((d) => d.i));
        const a = axisOf(fs[0].s), col = this._color(fs[0].s.color);
        const ts = [...new Set(fs.flatMap((d) => inView(d.pts).filter((p) => p[1] !== null).map((p) => p[0])))].sort((p, q) => p - q);
        const at = (d, t) => { const p = d.pts[lowerBound(d.pts, t)]; return p && p[0] === t ? p[1] : null; };
        let seg = [];
        const flush = () => {
          if (seg.length >= 2) {
            const cv = curveOf(fs[0]), upP = seg.map((r) => [X(r[0]), a.Y(r[2])]), loP = seg.map((r) => [X(r[0]), a.Y(r[1])]);
            const up = linePath(upP, cv), loF = linePath(loP, cv), lastP = loP[loP.length - 1];
            // the lower edge walked backwards: a step holds its value from its own point to the next, so V before H
            const back = cv === 'stepline' ? `L${lastP[0].toFixed(1)},${lastP[1].toFixed(1)}${loP.slice(0, -1).reverse().map((q) => `V${q[1].toFixed(1)}H${q[0].toFixed(1)}`).join('')}` : `L${linePath([...loP].reverse(), cv).slice(1)}`;
            areas += `<path class="fan" d="${up}${back}Z" style="fill:${col}" fill-opacity=".2"/><path d="${up}" fill="none" style="stroke:${col}" stroke-width="1" opacity=".55"/><path d="${loF}" fill="none" style="stroke:${col}" stroke-width="1" opacity=".55"/>`;
          }
          seg = [];
        };
        for (const t of ts) {
          const v = fs.map((d) => at(d, t)).filter((x) => x !== null);
          if (v.length) seg.push([t, Math.min(...v), Math.max(...v)]); else flush();
        }
        flush();
      }
    }
    // monthly column charts (analysis): the same month a year earlier as a dashed outline (the stack total when stacked)
    const ghostOn = c.analysis && fxk('ghost') && slotT >= 20 * DAY && colSeries.length > 0;
    let ghosts = '';
    const ghostAt = (d, t) => {
      const dt = new Date(t), m = dt.getMonth(), y = dt.getFullYear() - 1;
      const pick = (s) => { const p = s.pts.find((q) => { const e = new Date(q[0]); return q[1] !== null && e.getMonth() === m && e.getFullYear() === y; }); return p ? p[1] : null; };
      if (!c.stacked) return pick(d);
      let sum = 0, any = false;
      for (const s of colSeries) { if (axisOf(s.s) !== axisOf(d.s)) continue; const v = pick(s); if (v !== null) { any = true; if (v > 0) sum += v; } }
      return any ? sum : null;
    };
    vis.forEach((d) => {
      const ty = typeOf(d), a = axisOf(d.s), col = this._color(d.s.color), base = a.Y(Math.max(a.lo, Math.min(a.hi, 0)));
      const st = stack[d.i];
      if (fanSet.has(d.i) || heatSet.has(d.i)) return;
      if (ty === 'column') {
        const gi = c.stacked ? 0 : colSeries.indexOf(d);
        const op = d.s.opacity !== undefined ? d.s.opacity : 1;
        const thr = Array.isArray(d.s.color_threshold) ? d.s.color_threshold.map((x) => ({ v: Number(x.value), c: x.color })).filter((x) => isFinite(x.v)).sort((p, q) => p.v - q.v) : null;
        // effects: on by default for price-coloured columns; a series can force it with effects: true / false
        const fxOn = c.effects !== false && (d.s.effects === true || (d.s.effects !== false && thr && thr.length > 0));
        let qHi = Infinity, qLo = -Infinity;
        if (fxOn) {
          const vv = (st || d.pts).filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve).map((p) => p[1]).sort((x, y) => x - y);
          if (vv.length >= 8) { qHi = vv[Math.floor(vv.length * 0.82)]; qLo = vv[Math.floor(vv.length * 0.12)]; }
        }
        // fewer particles per bar when the bars are thin, so a 7-day view is not crowded
        const density = Math.min(1, Math.max(0.7, colW / 4));
        (st || d.pts).forEach((p) => {
          const [t, v] = p; if (v === null || t < vs - slot || t > ve + slot) return;
          const lo = st ? a.Y(p[2]) : base, hi = st ? a.Y(p[3]) : a.Y(v);
          const x = X(t) - (slot * 0.72) / 2 + gi * colW;
          let fc = col; if (thr && thr.length) { fc = thr[0].c; for (const k of thr) if (v >= k.v) fc = k.c; }
          const yTop = Math.min(lo, hi), h = Math.max(0.6, Math.abs(lo - hi));
          // the price right now breathes with a soft glow
          if (fxOn && fxk('nowbar') && slotT && t <= now && now < t + slotT) cols += `<rect class="nowbar" x="${(x - 2).toFixed(2)}" y="${(yTop - 2).toFixed(1)}" width="${(colW + 4).toFixed(2)}" height="${(h + 4).toFixed(1)}" rx="3" filter="url(#glw)" style="fill:${this._color(fc)}"/>`;
          cols += `<rect x="${x.toFixed(2)}" y="${yTop.toFixed(1)}" width="${(colW - (colW > 3 ? 1 : 0)).toFixed(2)}" height="${h.toFixed(1)}" rx="${Math.min(3, colW / 3).toFixed(1)}" style="fill:${this._color(fc)}" fill-opacity="${op}"/>`;
          if (ghostOn && t >= vs && t <= ve && (!c.stacked || d === colSeries[0])) {
            const lv = ghostAt(d, t);
            if (lv !== null) {
              const gy = a.Y(lv), gt = Math.min(base, gy), gh = Math.abs(base - gy);
              if (gh > 0.5) ghosts += `<rect class="ghost" x="${(x - 1).toFixed(2)}" y="${gt.toFixed(1)}" width="${(colW + 1).toFixed(2)}" height="${gh.toFixed(1)}" rx="2" fill="none" style="stroke:var(--em-fg)" stroke-width="1.2" stroke-dasharray="3 2" opacity=".6"/>`;
            }
          }
          if (fxOn && t >= vs && t <= ve && (v >= qHi || v <= qLo || v < 0)) {
            // a fixed pseudo-random per bar, so the particles stay put when the card redraws
            const rnd = (k) => { const z = Math.sin((t / 9e5) * 12.9898 + k * 78.233) * 43758.5453; return z - Math.floor(z); };
            const cx = x + colW / 2, colr = this._color(fc);
            if (v >= qHi && v > 0) {
              const n = !fxk('particles') ? 0 : rnd(1) < 0.45 * density ? 2 : rnd(2) < 0.75 * density ? 1 : 0;
              for (let j = 0; j < n && nHot < 80; j++, nHot++) {
                fx += particle(cx + (rnd(3 + j) - 0.5) * Math.max(colW, 6), yTop - 2 - rnd(5 + j) * 10, 0.9 + rnd(7 + j) * 1.7, colr,
                  -(16 + rnd(9 + j) * 38), (rnd(11 + j) - 0.5) * 12, 2.8 + rnd(13 + j) * 3, rnd(15 + j), 0.5 + rnd(17 + j) * 0.45);
              }
            } else if (v < 0) {
              // a negative price: green drops fall from the bar (you are paid to use power)
              const n = !fxk('rain') ? 0 : rnd(1) < 0.5 * density ? 2 : 1;
              for (let j = 0; j < n && nCold < 50; j++, nCold++) {
                fx += particle(cx + (rnd(3 + j) - 0.5) * Math.max(colW, 6), yTop + h + rnd(5 + j) * 4, 1 + rnd(7 + j) * 1.2, '#34d399',
                  14 + rnd(9 + j) * 26, (rnd(11 + j) - 0.5) * 3, 1.6 + rnd(13 + j) * 1.4, rnd(15 + j), 0.55 + rnd(17 + j) * 0.4, 'drop');
              }
            } else if (v <= qLo) {
              const n = !fxk('particles') ? 0 : rnd(1) < 0.5 * density ? 2 : rnd(2) < 0.8 * density ? 1 : 0;
              for (let j = 0; j < n && nCold < 50; j++, nCold++) {
                fx += particle(cx + (rnd(3 + j) - 0.5) * Math.max(colW, 6), yTop + rnd(5 + j) * h * 0.9, 1.4 + rnd(7 + j) * 2.6, colr,
                  -(10 + rnd(9 + j) * 30 + h * 0.3), (rnd(11 + j) - 0.5) * 8, 3.2 + rnd(13 + j) * 3.2, rnd(15 + j), 0.35 + rnd(17 + j) * 0.4, 'bub');
              }
            }
          }
          if (labelsOn && colW > 14) cols += `<text x="${(x + colW / 2).toFixed(1)}" y="${(v >= 0 ? yTop - 4 : yTop + h + 11).toFixed(1)}" class="ax" text-anchor="middle">${esc(this._fmt(v, d.s.float_precision === undefined ? 1 : d.s.float_precision))}</text>`;
        });
        const money = !thr && fxk('best') && d.s.effects !== false && isMoney(d.s.unit);
        if (money) {
          const inV = (st || d.pts).filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve);
          const b = inV.length >= 3 ? inV.reduce((m, p) => (p[1] > m[1] ? p : m)) : null;
          if (b && b[1] > 0) {
            const x = X(b[0]) - (slot * 0.72) / 2 + gi * colW, yT = st ? a.Y(b[3]) : a.Y(b[1]), yB = st ? a.Y(b[2]) : base;
            cols = `<rect x="${x.toFixed(2)}" y="${yT.toFixed(1)}" width="${colW.toFixed(2)}" height="${Math.abs(yB - yT).toFixed(1)}" rx="3" filter="url(#glw)" style="fill:${col}" opacity=".75"/>` + cols;
            const star = (sx, sy, r) => `M${sx},${sy - r}Q${sx},${sy} ${sx + r},${sy}Q${sx},${sy} ${sx},${sy + r}Q${sx},${sy} ${sx - r},${sy}Q${sx},${sy} ${sx},${sy - r}Z`;
            for (let j = 0; j < 4; j++) fx += `<path class="twk" d="${star(x + colW / 2 + (j - 1.5) * Math.max(6, colW * 0.45), yT - 7 - (j % 2) * 8, 3 + (j % 2) * 1.5)}" style="fill:#ffd23f;animation-delay:${(j * 0.55).toFixed(2)}s"/>`;
            // a new record (the latest month is the best): confetti once, when the card is drawn
            if (firstDraw && fxk('confetti') && inV[inV.length - 1] === b) {
              for (let j = 0; j < 30; j++) {
                const r = (q) => { const z = Math.sin((j + 1) * 12.9898 + q * 78.233) * 43758.5453; return z - Math.floor(z); };
                confetti += `<rect class="cft" x="${(x0 + r(1) * PW).toFixed(1)}" y="${(y0 + r(2) * 12).toFixed(1)}" width="${(3 + r(3) * 3).toFixed(1)}" height="${(5 + r(4) * 4).toFixed(1)}" rx="1" style="fill:${['#ffd23f', '#22c55e', '#38bdf8', '#ff6ad5', '#fb923c'][j % 5]};--dx:${((r(5) - 0.5) * 60).toFixed(0)}px;--dy:${(PH * (0.6 + r(6) * 0.4)).toFixed(0)}px;--r:${(r(7) * 720 - 360).toFixed(0)}deg;animation-delay:${(r(8) * 0.6).toFixed(2)}s"/>`;
              }
            }
          }
        }
        return;
      }
      const curve = curveOf(d), sw = swOf(d), dash = dashOf(d);
      // the solar forecast (Solcast) is drawn stronger: a sun-yellow fill and an outline, so it reads among the prices
      const isSun = /solcast|pv_estimate/i.test(d.s.data_generator || '') && d.s.effects !== false;
      // the planned battery level: a soft glow under the curve and a pulsing dot where it is now
      const isPlanS = SPEC.planSeries.test(d.s.data_generator || '') && !d.s._bool && c.effects !== false && d.s.effects !== false;
      const glow = (path, colr) => `<path d="${path}" fill="none" style="stroke:${colr}" stroke-width="${(sw || 2.5) + 5}" opacity=".35" filter="url(#glw)" stroke-linecap="round" stroke-linejoin="round"/>`;
      // an area without outline on the price axis whose values vary (the sell price) hides behind the price columns:
      // it is drawn as a thin dashed line instead (a flat band such as the forecast zone stays an area)
      // charging from the sun on the plan curve (SPEC.solarRanges: [start, end] stretches, none for an integration without it)
      if (!solarSeries && !d.s._bool && SPEC.solarRanges) {
        const rs = SPEC.solarRanges(d, this._h, vs, ve);
        if (rs.length) {
          solarRanges = rs; solarSeries = d;
          defs.push(`<clipPath id="solclip">${solarRanges.map(([s0, s1]) => `<rect x="${X(s0).toFixed(1)}" y="0" width="${Math.max(1, X(s1) - X(s0)).toFixed(1)}" height="${HT}"/>`).join('')}</clipPath>`);
          defs.push(`<linearGradient id="solg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${SOLAR_COL}" stop-opacity=".42"/><stop offset="1" stop-color="${SOLAR_COL}" stop-opacity=".05"/></linearGradient>`);
        }
      }
      const priceLine = ty === 'area' && !isSun && !d.s._bool && sw === 0 && thrAxes.has(a) && new Set(d.pts.filter((p) => p[1] !== null).map((p) => p[1])).size > 3;
      const src = inView(st || d.pts);
      const px = src.map((p) => [X(p[0]), p[1] === null ? null : a.Y(st ? p[3] : p[1])]);
      let strokeCol = col;
      if (fillGrad && d.i === 0 && fillGrad.length) {
        const vert = (((ax.fill || {}).gradient || {}).type || 'horizontal') === 'vertical';
        defs.push(`<linearGradient id="fg${d.i}" x1="0" y1="0" x2="${vert ? 0 : 1}" y2="${vert ? 1 : 0}">${fillGrad.map((s) => `<stop offset="${Number(s.offset) / 100}" style="stop-color:${s.color}"/>`).join('')}</linearGradient>`);
        strokeCol = `url(#fg${d.i})`;
      }
      for (const seg of segments(px)) {
        const path = linePath(seg, curve);
        if (priceLine) {
          lines += `<path d="${path}" fill="none" style="stroke:${col}" stroke-width="1.6" stroke-dasharray="5 4" stroke-linejoin="round" opacity=".9"/>`;
        } else if (ty === 'area') {
          const op = isSun ? 0.4 : d.s.opacity !== undefined ? d.s.opacity : 0.35;
          if (!defs.some((x) => x.includes(`id="ag${d.i}"`))) defs.push(`<linearGradient id="ag${d.i}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" style="stop-color:${isSun ? '#ffd23f' : col}" stop-opacity="${op}"/><stop offset="1" style="stop-color:${col}" stop-opacity="${(op * 0.35).toFixed(3)}"/></linearGradient>`);
          let lower;
          if (st) {
            const low = inView(st).map((p) => [X(p[0]), a.Y(p[2])]).filter((p, k, arr) => p[0] >= seg[0][0] - 0.01 && p[0] <= seg[seg.length - 1][0] + 0.01).reverse();
            lower = low.length ? `L${low.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join('L')}` : `L${seg[seg.length - 1][0].toFixed(1)},${base.toFixed(1)}L${seg[0][0].toFixed(1)},${base.toFixed(1)}`;
          } else lower = `L${seg[seg.length - 1][0].toFixed(1)},${base.toFixed(1)}L${seg[0][0].toFixed(1)},${base.toFixed(1)}`;
          areas += `<path d="${path}${lower}Z" style="fill:url(#ag${d.i})"/>`;
          if (isPlanS && fxk('planglow')) areas += glow(path, col);
          // the sun's outline lies on top of the price columns, its fill stays behind them
          const outline = `<path d="${path}" fill="none" style="stroke:${isSun ? '#ffb020' : col}" stroke-width="${isSun ? Math.max(2, sw) : sw}" stroke-linejoin="round"${dash ? ` stroke-dasharray="${dash}"` : ''}/>`;
          if (isSun) lines += outline; else if (sw > 0) areas += outline;
        } else if (ty === 'line' && sw === 0 && (Array.isArray(msize) ? msize[d.i] : msize) > 0
          && (d.s.connect_points === true || (d.s.connect_points !== false && /attributes\.bands\b/.test(d.s.data_generator || '')))) {
          // points-only series: a soft line between averages per band (set connect_points: true / false to choose);
          // single drives or measurements stay loose points, since a line between them would show a trend that is not there
          lines += `<path d="${path}" fill="none" style="stroke:${col}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" opacity=".6"/>`;
        } else if (sw > 0 || sw === undefined) {
          if (isPlanS && fxk('planglow')) lines += glow(path, strokeCol);
          lines += `<path d="${path}" fill="none" style="stroke:${strokeCol}" stroke-width="${sw || 2.5}" stroke-linejoin="round" stroke-linecap="round"${dash ? ` stroke-dasharray="${dash}"` : ''}/>`;
        }
      }
      // solar charging: the curve turns sun-yellow (with a yellow tint below) where the sun charges the battery
      if (d === solarSeries) {
        for (const seg of segments(px)) {
          const path = linePath(seg, curve);
          areas += `<path d="${path}L${seg[seg.length - 1][0].toFixed(1)},${base.toFixed(1)}L${seg[0][0].toFixed(1)},${base.toFixed(1)}Z" clip-path="url(#solclip)" style="fill:url(#solg)"/>`;
          lines += `<path d="${path}" clip-path="url(#solclip)" fill="none" style="stroke:${SOLAR_COL}" stroke-width="${((sw || 2.5) + 0.5).toFixed(1)}" stroke-linecap="round" stroke-linejoin="round"/>`;
        }
        if (fxk('sunsparks')) {
          let n = 0;
          for (const p of d.pts) {
            if (p[1] === null || n >= 30 || !solarRanges.some(([s0, s1]) => p[0] >= s0 && p[0] < s1) || p[0] < vs || p[0] > ve) continue;
            const r0 = (q) => { const z = Math.sin((p[0] / 9e5) * 12.9898 + q * 78.233) * 43758.5453; return z - Math.floor(z); };
            for (let j = 0; j < 2 && n < 30; j++, n++) fx += particle(X(p[0]) + (r0(3 + j) - 0.5) * 10, a.Y(p[1]) - r0(5 + j) * 5, 0.8 + r0(7 + j) * 1.4, r0(19 + j) < 0.5 ? '#ffd36a' : SOLAR_COL, -(12 + r0(9 + j) * 30), (r0(11 + j) - 0.5) * 8, 3 + r0(13 + j) * 3, r0(15 + j), 0.45 + r0(17 + j) * 0.45);
          }
        }
      }
      if (isPlanS && now >= vs && now <= ve) {
        const arr = d.pts, j = lowerBound(arr, now), p0 = arr[j - 1], p1 = arr[j];
        let v = null;
        if (p0 && p0[1] !== null) { v = p0[1]; if (curve !== 'stepline' && p1 && p1[1] !== null && p1[0] > p0[0]) v = p0[1] + ((p1[1] - p0[1]) * (now - p0[0])) / (p1[0] - p0[0]); }
        else if (p1 && p1[1] !== null) v = p1[1];
        if (v !== null && fxk('nowdot')) {
          const x = X(now).toFixed(1), y = a.Y(v).toFixed(1);
          marks += `<circle class="ping" cx="${x}" cy="${y}" r="5" style="fill:${col}"/><circle cx="${x}" cy="${y}" r="4.5" style="fill:${col};stroke:var(--em-bg)" stroke-width="2"/>`;
        }
      }
      // history: the latest value pulses (a live dot at the end of the line)
      if (d.s.history && fxk('livedot')) {
        const lp = [...d.pts].reverse().find((p) => p[1] !== null);
        // the current value is added at "now", a moment after the window was set: allow a minute
        if (lp && lp[0] >= vs && lp[0] <= ve + 6e4) {
          const x = X(Math.min(lp[0], ve)).toFixed(1), y = a.Y(lp[1]).toFixed(1);
          marks += `<circle class="ping" cx="${x}" cy="${y}" r="4" style="fill:${col}"/><circle cx="${x}" cy="${y}" r="3.5" style="fill:${col};stroke:var(--em-bg)" stroke-width="2"/>`;
        }
      }
      // sun sparks: rise from the top of a solar forecast curve where the production is high (Solcast data, or effects: true)
      const sunFx = fxk('sunsparks') && d.s.effects !== false && (d.s.effects === true || /solcast|pv_estimate/i.test(d.s.data_generator || ''));
      if (sunFx) {
        const shown = src.filter((p) => p[1] !== null && p[1] > 0 && p[0] >= vs && p[0] <= ve);
        const vals = shown.map((p) => p[1]).sort((x, y) => x - y);
        if (vals.length >= 4) {
          const q = vals[Math.floor(vals.length * 0.6)];
          const dens = Math.min(1, Math.max(0.25, PW / Math.max(1, shown.length) / 5));
          const rnd = (t, k) => { const z = Math.sin((t / 9e5) * 12.9898 + k * 78.233 + d.i) * 43758.5453; return z - Math.floor(z); };
          let n = 0;
          for (const p of shown) {
            if (p[1] < q) continue;
            const t = p[0], k = rnd(t, 1) < 0.35 * dens ? 2 : rnd(t, 2) < 0.6 * dens ? 1 : 0;
            for (let j = 0; j < k && n < 60; j++, n++) {
              fx += particle(X(t) + (rnd(t, 3 + j) - 0.5) * 8, a.Y(p[1]) - rnd(t, 5 + j) * 6, 0.8 + rnd(t, 7 + j) * 1.6, rnd(t, 19 + j) < 0.5 ? '#ffd36a' : col,
                -(14 + rnd(t, 9 + j) * 36), (rnd(t, 11 + j) - 0.5) * 10, 3 + rnd(t, 13 + j) * 3, rnd(t, 15 + j), 0.45 + rnd(t, 17 + j) * 0.45);
            }
          }
        }
      }
      const ms = Array.isArray(msize) ? msize[d.i] : msize;
      if (ms > 0) for (const p of px) if (p[1] !== null) marks += `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="${Math.min(5, ms * 0.8).toFixed(1)}" style="fill:${col};stroke:var(--em-bg)" stroke-width="1.5"/>`;
      if (labelsOn) for (const p of src) if (p[1] !== null && p[0] >= vs && p[0] <= ve) marks += `<text x="${X(p[0]).toFixed(1)}" y="${(a.Y(p[1]) - 7).toFixed(1)}" class="ax" text-anchor="middle">${esc(this._fmt(p[1], d.s.float_precision === undefined ? 1 : d.s.float_precision))}</text>`;
    });
    if (heat) {
      const inW = (d) => d.pts.filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve);
      const ts = [...new Set(heatS.flatMap((d) => inW(d).map((p) => p[0])))].sort((p, q) => p - q);
      let dmin = DAY; for (let i = 1; i < ts.length; i++) if (ts[i] - ts[i - 1] > 0) dmin = Math.min(dmin, ts[i] - ts[i - 1]);
      const cw = Math.max(2, (dmin / span) * PW - 2), rh = PH / heatS.length;
      const mx = Math.max(1e-9, ...heatS.flatMap((d) => inW(d).map((p) => Math.abs(p[1]))));
      heatS.forEach((d, r) => {
        const y = y0 + r * rh;
        g += `<text x="${(x0 - 6).toFixed(1)}" y="${(y + rh / 2 + 3.5).toFixed(1)}" class="ax" text-anchor="end">${esc(d.s.name || '')}</text>`;
        for (const p of inW(d)) {
          const x = X(p[0]) - cw / 2;
          cols += `<rect class="hm" x="${x.toFixed(1)}" y="${(y + 1).toFixed(1)}" width="${cw.toFixed(1)}" height="${Math.max(1, rh - 2).toFixed(1)}" rx="3" style="fill:#fb923c" fill-opacity="${(0.08 + 0.82 * (Math.abs(p[1]) / mx)).toFixed(2)}"/>`;
          if (cw >= 30 && rh >= 14) cols += `<text x="${(x + cw / 2).toFixed(1)}" y="${(y + rh / 2 + 3).toFixed(1)}" text-anchor="middle" style="fill:var(--em-fg);font-size:9px">${esc(this._fmt(p[1], 2))}</text>`;
        }
      });
    }
    // analysis pages (the mirror marks their charts with analysis: true); never on price or plan charts
    if (c.analysis && !thrAxes.size && !vis.some((d) => SPEC.planSeries.test(d.s.data_generator || ''))) {
      let ana = '';
      // the highest and lowest point of the main curve get a breathing dot and their value
      const pkS = fxk('peaks') ? vis.find((d) => ['line', 'area'].includes(typeOf(d)) && !heatSet.has(d.i) && !fanSet.has(d.i) && !d.s._bool && swOf(d) > 0 && !((Array.isArray(msize) ? msize[d.i] : msize) > 0)) : null;
      if (pkS) {
        const a = axisOf(pkS.s), val = (p) => (stack[pkS.i] ? p[3] : p[1]);
        const src = (stack[pkS.i] || pkS.pts).filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve);
        if (src.length >= 6) {
          let hi = src[0], lo = src[0];
          for (const p of src) { if (val(p) > val(hi)) hi = p; if (val(p) < val(lo)) lo = p; }
          if (val(hi) > val(lo)) {
            const col = this._color(pkS.s.color);
            const pin = (p, up) => {
              const x = X(p[0]), y = a.Y(val(p)), lab = this._val(pkS.s, val(p)), lw = lab.length * 6 + 12;
              const xm = Math.max(x0 + lw / 2, Math.min(x1 - lw / 2, x));
              let ly = up ? y - 22 : y + 8;
              if (ly < y0) ly = y + 8;
              if (ly + 15 > y1) ly = y - 22;
              return `<circle class="pk" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="5" style="fill:${col}"/><circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="3" style="fill:${col};stroke:var(--em-bg)" stroke-width="1.5"/>`
                + `<rect x="${(xm - lw / 2).toFixed(1)}" y="${ly.toFixed(1)}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:var(--em-bg);stroke:${col}" stroke-width="1" opacity=".92"/><text x="${xm.toFixed(1)}" y="${(ly + 10.5).toFixed(1)}" text-anchor="middle" style="fill:${col};font-size:10px;font-weight:700">${esc(lab)}</text>`;
            };
            ana += pin(hi, true) + pin(lo, false);
          }
        }
      }
      // column charts: a dashed line at the average (of the stack totals when the columns are stacked)
      const cs = colSeries.filter((d) => !d.s._bool);
      if (fxk('avgline') && cs.length) {
        const d = cs[0], a = axisOf(d.s), tot = new Map();
        for (const s of (c.stacked ? cs.filter((x) => axisOf(x.s) === a) : [d])) for (const p of s.pts) if (p[1] !== null && p[0] >= vs && p[0] <= ve) tot.set(p[0], (tot.get(p[0]) || 0) + p[1]);
        const vals = [...tot.values()];
        if (vals.length >= 3) {
          const m = vals.reduce((s, v) => s + v, 0) / vals.length, y = a.Y(m);
          const lab = `${AVG_TXT[lang.slice(0, 2)] || AVG_TXT.en} ${this._val(d.s, m)}`, lw = lab.length * 5.8 + 12;
          ana += `<g class="avg"><line x1="${x0}" x2="${x1}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}" style="stroke:var(--em-fg)" stroke-width="1.2" stroke-dasharray="6 4" opacity=".6"/>`
            + `<rect x="${(x0 + 4).toFixed(1)}" y="${(y - 7.5).toFixed(1)}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:var(--em-fg)" opacity=".85"/><text x="${(x0 + 4 + lw / 2).toFixed(1)}" y="${(y + 3).toFixed(1)}" text-anchor="middle" style="fill:var(--em-bg);font-size:9.5px;font-weight:700">${esc(lab)}</text></g>`;
        }
      }
      // a curve that goes both above and below zero: a soft surface towards the zero line, stronger above than below
      // (the series' own colour, since above or below zero is not good or bad on every chart)
      const zfS = fxk('zerofill') ? vis.find((d) => typeOf(d) === 'line' && !heatSet.has(d.i) && !fanSet.has(d.i) && !d.s._bool && swOf(d) > 0 && d.pts.some((p) => p[1] !== null && p[1] > 0 && p[0] >= vs && p[0] <= ve) && d.pts.some((p) => p[1] !== null && p[1] < 0 && p[0] >= vs && p[0] <= ve)) : null;
      if (zfS) {
        const a = axisOf(zfS.s), col = this._color(zfS.s.color), zy = a.Y(0);
        const px = inView(zfS.pts).map((p) => [X(p[0]), p[1] === null ? null : a.Y(p[1])]);
        defs.push(`<clipPath id="zfa${zfS.i}"><rect x="${x0}" y="${y0}" width="${PW}" height="${Math.max(0, zy - y0).toFixed(1)}"/></clipPath><clipPath id="zfb${zfS.i}"><rect x="${x0}" y="${zy.toFixed(1)}" width="${PW}" height="${Math.max(0, y1 - zy).toFixed(1)}"/></clipPath>`);
        for (const seg of segments(px)) {
          const shape = `${linePath(seg, curveOf(zfS))}L${seg[seg.length - 1][0].toFixed(1)},${zy.toFixed(1)}L${seg[0][0].toFixed(1)},${zy.toFixed(1)}Z`;
          areas += `<path class="zf" d="${shape}" clip-path="url(#zfa${zfS.i})" style="fill:${col}" fill-opacity=".2"/><path class="zf" d="${shape}" clip-path="url(#zfb${zfS.i})" style="fill:${col}" fill-opacity=".09"/>`;
        }
      }
      // "you are here": on a chart whose x axis is a quantity (kW, %, °C) the live value gets a line and a label
      if (fxk('youhere') && xf) {
        const xq = xQuantity(xf, vs, ve, fake), unit = xq ? xq.unit : '';
        if (xq) {
          const L = LTXT[lang.slice(0, 2)] || LTXT.en, st = this._h.states, live = c.live || {};
          let v = null, lab = '';
          if (/kW(?!h)/i.test(unit)) {
            // the power sensor SPEC names for this integration (the battery's or the charger's)
            const id = SPEC.livePower(integ, live);
            this._liveWatch = id ? [id] : [];
            const w = id && st[id] ? watts(st[id]) : null;
            if (w !== null && Math.abs(w) >= 100) { v = Math.abs(w) / 1000; lab = `${L.now} ${this._fmt(v, 1)} kW`; }
          } else if (/%/.test(unit)) {
            this._liveWatch = live.soc ? [live.soc] : [];
            const x = live.soc && st[live.soc] ? toNum(st[live.soc].state) : null;
            if (x !== null) { v = x; lab = `${SPEC.socLabel(L)}: ${this._fmt(x, 0)} %`; }
          } else if (/°/.test(unit)) {
            const wx = live.temp || Object.keys(st).find((k) => k.startsWith('weather.') && toNum((st[k].attributes || {}).temperature) !== null);
            if (wx && st[wx]) {
              this._liveWatch = [wx];
              const x = live.temp ? toNum(st[wx].state) : toNum(st[wx].attributes.temperature);
              if (x !== null) { v = x; lab = `${L.today} ${this._fmt(x, 1)} °C`; }
            }
          }
          if (v !== null) {
            const t = xq.toT(v);
            if (t >= vs && t <= ve) {
              const x = X(t), lw = lab.length * 6 + 14, xm = Math.max(x0 + lw / 2, Math.min(x1 - lw / 2, x));
              ana += `<g class="you"><line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y0 + 15}" y2="${y1}" style="stroke:#38bdf8" stroke-width="1.5" stroke-dasharray="4 3"/>`
                + `<rect x="${(xm - lw / 2).toFixed(1)}" y="${y0}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:#38bdf8"/><text x="${xm.toFixed(1)}" y="${y0 + 10.5}" text-anchor="middle" style="fill:#04263b;font-size:10px;font-weight:700">${esc(lab)}</text></g>`;
            }
          }
        }
      }
      // line fit: least squares through [t, v] points, with the spread of the points around it
      const fit = (ps, fixedB) => {
        const n = ps.length, mt = ps.reduce((s, p) => s + p[0], 0) / n, mv = ps.reduce((s, p) => s + p[1], 0) / n;
        let sxx = 0, sxy = 0; for (const p of ps) { sxx += (p[0] - mt) ** 2; sxy += (p[0] - mt) * (p[1] - mv); }
        const b = fixedB !== undefined ? fixedB : sxx ? sxy / sxx : 0, a0 = mv - b * mt;
        const sd = n > 2 ? Math.sqrt(ps.reduce((s, p) => s + (p[1] - (a0 + b * p[0])) ** 2, 0) / (n - 2)) : 0;
        return { b, a0, sd, se: sxx ? sd / Math.sqrt(sxx) : Infinity, at: (t) => a0 + b * t };
      };
      const pill = (x, y, txt, cls) => { const lw = txt.length * 5.9 + 14; return `<g class="${cls}"><rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:var(--em-bg);stroke:var(--em-fg)" stroke-width=".8" opacity=".92"/><text x="${(x + lw / 2).toFixed(1)}" y="${(y + 10.5).toFixed(1)}" text-anchor="middle" style="fill:var(--em-fg);font-size:10px;font-weight:700">${esc(txt)}</text></g>`; };
      const L2 = LTXT[lang.slice(0, 2)] || LTXT.en;
      // point charts (single drives, loss samples): a fitted line with the spread of the points, and the slope per x unit.
      // A chart that already has a learned curve keeps it (no second line); a slope the integration publishes is used as is.
      if (fxk('trend') && xf) {
        const xq = xQuantity(xf, vs, ve, fake), xu = xq ? xq.unit : '';
        const band = (d) => d.s.connect_points === true || (d.s.connect_points !== false && /attributes\.bands\b/.test(d.s.data_generator || ''));
        const inW = (d) => d.pts.filter((p) => p[1] !== null && p[0] >= vs && p[0] <= ve);
        const scat = vis.filter((d) => typeOf(d) === 'line' && swOf(d) === 0 && (Array.isArray(msize) ? msize[d.i] : msize) > 0 && !band(d) && inW(d).length >= 5);
        const learned = vis.some((d) => typeOf(d) === 'line' && swOf(d) > 0 && d.pts.filter((p) => p[1] !== null).length >= 2);
        if (scat.length && xq && xu) {
          const upm = xq.perMs, at0 = (this._h.states[scat[0].s.entity] || {}).attributes || {};
          let slope = at0.temperature_fit && /°/.test(xu) && isFinite(Number(at0.temperature_fit.per_degree)) ? Number(at0.temperature_fit.per_degree) : null;
          if (!learned) {
            for (const d of scat) {
              const ps = inW(d), f = fit(ps, slope !== null && d === scat[0] ? slope * upm : undefined), a = axisOf(d.s), col = this._color(d.s.color);
              const ta = ps[0][0], tb = ps[ps.length - 1][0];
              ana += `<g class="trend"><path d="M${X(ta).toFixed(1)},${a.Y(f.at(ta) + f.sd).toFixed(1)}L${X(tb).toFixed(1)},${a.Y(f.at(tb) + f.sd).toFixed(1)}L${X(tb).toFixed(1)},${a.Y(f.at(tb) - f.sd).toFixed(1)}L${X(ta).toFixed(1)},${a.Y(f.at(ta) - f.sd).toFixed(1)}Z" style="fill:${col}" fill-opacity=".12"/>`
                + `<line x1="${X(ta).toFixed(1)}" y1="${a.Y(f.at(ta)).toFixed(1)}" x2="${X(tb).toFixed(1)}" y2="${a.Y(f.at(tb)).toFixed(1)}" style="stroke:${col}" stroke-width="1.8" stroke-dasharray="6 4"/></g>`;
              if (slope === null && d === scat[0]) slope = f.b / upm;
            }
          }
          if (slope !== null) ana += pill(x0 + 4, y1 - 19, `≈ ${slope >= 0 ? '+' : '−'}${this._fmt(Math.abs(slope), 2)}${String(scat[0].s.unit || '').trimEnd()} ${L2.per} ${xu}`, 'trend');
        }
      }
      // battery capacity over time: a fitted line, and the year it reaches 80 % of the start only when the decline clearly
      // stands out from the scatter (at least 4 months over 4 months' time, slope at least 3 standard errors) and is plausible
      if (fxk('projection') && !xf) {
        const cands = vis.filter((d) => /capacity/i.test(d.s.data_generator || '') && !d.s._bool).map((d) => ({ d, ps: d.pts.filter((p) => p[1] !== null) })).sort((p, q) => q.ps.length - p.ps.length);
        const best = cands[0];
        if (best && best.ps.length >= 2) {
          const { d, ps } = best, a = axisOf(d.s), col = this._color(d.s.color);
          let txt = L2.nodecl;
          if (ps.length >= 4 && ps[ps.length - 1][0] - ps[0][0] >= 120 * DAY) {
            const f = fit(ps), t0 = ps[0][0], ta = Math.max(vs, t0), tb = Math.min(ve, Math.max(ps[ps.length - 1][0], now));
            if (tb > ta) ana += `<line class="proj" x1="${X(ta).toFixed(1)}" y1="${a.Y(f.at(ta)).toFixed(1)}" x2="${X(tb).toFixed(1)}" y2="${a.Y(f.at(tb)).toFixed(1)}" style="stroke:${col}" stroke-width="1.8" stroke-dasharray="6 4" opacity=".85"/>`;
            if (f.b < 0 && -f.b / f.se >= 3) {
              const t80 = (0.8 * f.at(t0) - f.a0) / f.b;
              if (t80 > now && t80 < now + 30 * 365 * DAY) txt = L2.cap80.replace('{y}', String(new Date(t80).getFullYear()));
            }
          }
          ana += pill(x0 + 4, y0 + 2, txt, 'proj');
        }
      }
      if (ana) marks += `<g class="ana">${ana}</g>`;
    }
    // analysis column charts: a tile per series with the last complete period, the change from the period before and a
    // sparkline; the running period (this month or day) is only shown as "so far", since it is not complete
    let kpts = '';
    // not with an x formatter of the chart's own (weekday names on stand-in dates): the tiles would name those dates
    if (c.analysis && fxk('kpitiles') && !this._hasXf && colSeries.length && slotT >= 0.9 * DAY) {
      const month = slotT >= 20 * DAY, L = LTXT[lang.slice(0, 2)] || LTXT.en, pf = month ? 'MMM' : 'ddd d/M';
      const running = (t) => { const a1 = new Date(t), b1 = new Date(now); return a1.getFullYear() === b1.getFullYear() && a1.getMonth() === b1.getMonth() && (month || a1.getDate() === b1.getDate()); };
      kpts = colSeries.filter((d) => !d.s._bool).slice(0, 4).map((d) => {
        const ps = d.pts.filter((p) => p[1] !== null && p[0] <= ve && (p[0] <= now || running(p[0])));
        const run = ps.length && running(ps[ps.length - 1][0]) ? ps[ps.length - 1] : null;
        const done = run ? ps.slice(0, -1) : ps;
        if (done.length < 2) return '';
        const cur = done[done.length - 1], prev = done[done.length - 2], diff = cur[1] - prev[1];
        const maxAbs = Math.max(...done.map((p) => Math.abs(p[1])), 1e-9);
        // a percentage only when the earlier value is not close to zero; otherwise the difference itself
        const arrow = diff > 0 ? '▲' : diff < 0 ? '▼' : '=';
        const dtxt = Math.abs(prev[1]) >= 0.05 * maxAbs ? `${arrow} ${this._fmt(Math.abs((diff / Math.abs(prev[1])) * 100), 0)} %` : `${arrow} ${this._val(d.s, Math.abs(diff))}`;
        const sp = done.slice(-12), lo = Math.min(...sp.map((p) => p[1])), hi = Math.max(...sp.map((p) => p[1])), rg = hi - lo || 1;
        const xy = sp.map((p, i) => [sp.length > 1 ? (i / (sp.length - 1)) * 62 + 1 : 32, 16 - ((p[1] - lo) / rg) * 14]);
        const last = xy[xy.length - 1];
        return `<div class="kpt" style="--c:${this._color(d.s.color)}"><div class="n">${esc(d.s.name || '')} · ${esc(fmtDate(cur[0], pf, lang))}</div>`
          + `<div class="row"><b>${esc(this._val(d.s, cur[1]))}</b><svg viewBox="0 0 64 18" width="64" height="18" aria-hidden="true"><polyline points="${xy.map((q) => `${q[0].toFixed(1)},${q[1].toFixed(1)}`).join(' ')}" fill="none" style="stroke:var(--c)" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/><circle cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="2.2" style="fill:var(--c)"/></svg></div>`
          + `<div class="d">${dtxt} ${esc(L.prev)} ${esc(fmtDate(prev[0], pf, lang))}${run ? ` · ${esc(fmtDate(run[0], pf, lang))} ${esc(L.running)}: ${esc(this._val(d.s, run[1]))}` : ''}</div></div>`;
      }).join('');
      if (kpts) kpts = `<div class="kpts">${kpts}</div>`;
    }
    for (const m of ((ax.markers || {}).discrete || [])) {
      const d = vis.find((x) => x.i === m.seriesIndex); if (!d) continue;
      const p = d.pts[m.dataPointIndex]; if (!p || p[1] === null) continue;
      if (fxk('payback')) marks += `<circle class="ping" cx="${X(p[0]).toFixed(1)}" cy="${axisOf(d.s).Y(p[1]).toFixed(1)}" r="${Number(m.size) || 5}" style="fill:${m.fillColor || d.s.color}"/>`;
      marks += `<circle cx="${X(p[0]).toFixed(1)}" cy="${axisOf(d.s).Y(p[1]).toFixed(1)}" r="${Number(m.size) || 5}" style="fill:${m.fillColor || d.s.color};stroke:${m.strokeColor === '#ffffff' ? 'var(--em-bg)' : m.strokeColor || 'var(--em-bg)'}" stroke-width="2"/>`;
    }
    this._revealed = true;
    g += `<g><g ${clip}>${shade}${spots}${areas}${cols}${ghosts}</g>${fx ? `<g class="fx" clip-path="url(#clipfx)">${fx}</g>` : ''}<g ${clip}>${lines}</g>${marks}${spotLabels}</g>${confetti}`;
    // now marker
    if ((c.now || {}).show && now >= vs && now <= ve) {
      const x = X(now), lab = (c.now || {}).label || T.now;
      g += `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y0}" y2="${y1}" style="stroke:var(--em-fg)" stroke-width="1.2" stroke-dasharray="4 3" opacity=".7"/>`;
      const lw = lab.length * 6.2 + 12;
      g += `<rect x="${(x - lw / 2).toFixed(1)}" y="${y0 - 2}" width="${lw.toFixed(1)}" height="15" rx="7.5" style="fill:var(--em-fg)"/><text x="${x.toFixed(1)}" y="${y0 + 8.5}" text-anchor="middle" style="fill:var(--em-bg);font-size:10px;font-weight:700">${esc(lab)}</text>`;
    }
    g += `<g id="cur" style="opacity:0;pointer-events:none"><line x1="0" x2="0" y1="${y0}" y2="${y1}" style="stroke:var(--em-fg)" stroke-width="1" opacity=".45"/></g><g id="dots" style="pointer-events:none"></g>`;
    const empty = !vis.some((d) => d.pts.some((p) => p[1] !== null && p[0] >= vs && p[0] <= ve));
    const noData = ((ax.noData || {}).text) || T.nodata;
    const svg = `<svg width="${W}" height="${HT}" viewBox="0 0 ${W} ${HT}" role="img" aria-label="${esc(hd.title || 'graf')}"><defs><clipPath id="clip"><rect x="${x0}" y="${y0 - 1}" width="${PW}" height="${PH + 2}"/></clipPath><clipPath id="clipfx"><rect x="${x0}" y="0" width="${PW}" height="${y1}"/></clipPath><filter id="glw" x="-5%" y="-40%" width="110%" height="180%"><feGaussianBlur stdDeviation="3.5"/></filter>${defs.join('')}</defs>${g}</svg>`;
    // legend
    const lg = ax.legend || {};
    const legendItems = data.filter((d) => (d.s.show || {}).in_legend !== false && String(d.s.name || '').trim());
    const legend = lg.show !== false && (legendItems.length > 1 || lg.showForSingleSeries)
      ? `<div class="legend">${legendItems.map((d) => { const lv = (d.s.show || {}).legend_value !== false ? this._lastValue(d.pts) : null; return `<button data-s="${d.i}" aria-pressed="${!this._hidden.has(d.i)}"><i class="${d.s._bool && fxk('legendpulse') && this._lastValue(d.pts) >= 0.5 ? 'on' : ''}" style="background:${this._color(d.s.color)}"></i>${esc(d.s.name)}${lv !== null ? ` <b>${esc(this._val(d.s, lv))}</b>` : ''}</button>`; }).join('')}</div>` : '';
    const solarChip = solarRanges.length ? `<span class="lgx"><i style="background:${SOLAR_COL}"></i>${esc(SOLAR_TXT[lang.slice(0, 2)] || SOLAR_TXT.en)}</span>` : '';
    const ghostChip = ghosts ? `<span class="lgx"><i class="gh"></i>${esc((LTXT[lang.slice(0, 2)] || LTXT.en).lastyear)}</span>` : '';
    const chips = solarChip + ghostChip;
    const legend2 = !chips ? legend : legend ? legend.replace(/<\/div>$/, `${chips}</div>`) : `<div class="legend">${chips}</div>`;
    const errs = data.filter((d) => d.err);
    const foot = (c.show || {}).last_updated || errs.length || this._zoom
      ? `<div class="foot"><span>${this._zoom ? `<button class="nav" data-pan="-1" aria-label="${esc(T.back)}">‹</button>${esc(fmtDate(vs, this._zoom >= 7 * DAY ? 'd/M' : 'ddd HH:mm', lang))} – ${esc(fmtDate(ve, this._zoom >= 7 * DAY ? 'd/M' : 'ddd HH:mm', lang))}<button class="nav" data-pan="1" aria-label="${esc(T.fwd)}">›</button>` : ''}${errs.length ? `<span class="warn">⚠ ${errs.map((d) => esc(d.s.name || d.s.entity)).join(', ')}: ${T.err}</span>` : ''}</span><span>${(c.show || {}).last_updated ? `${T.updated} ${fmtDate(this._updated, 'HH:mm', lang)}` : ''}</span></div>` : '';
    // a plan chart (the planned battery level) gets the plan boxes under it
    let kpis = '';
    if (integ && c.plan_boxes !== false && c.series.some((s) => SPEC.planSeries.test(s.data_generator || ''))) {
      const ctx = { _h: this._h, _c: c, _lang: lang, _num: (v, dp) => this._fmt(v, dp), _day: EmStatusCard.prototype._day };
      const ins = SPEC.insights(ctx, integ);
      if (ins.length) kpis = `<div class="kpis">${ins.map((x) => `<button class="kpi" data-ke="${esc(x.e || '')}" style="--c:${x.c}"><div class="l">${esc(x.l)}</div><div class="v${x.v === '–' ? ' none' : ''}">${esc(x.v)}</div><div class="s">${esc(x.s)}</div></button>`).join('')}</div>`;
    }
    renderInto(this.shadowRoot, `<style>${CSS}</style><ha-card class="ap-${ap}">${top}${states}${kpts}
      <div class="plot" style="height:${HT}px">${empty ? `<div class="empty" style="height:${HT}px">${esc(noData)}</div>` : `${svg}<div class="tip"></div>`}</div>${legend2}${kpis}${foot}</ha-card>`);
    if (!empty) this._bindTip({ vis, X, axisOf, vs, ve, x0, x1, y0, y1, slot, fake, typeOf, curveOf, swOf, stack, span, solarRanges, heat });
  }
  _bindTip(k0) {
    const plot = this.shadowRoot.querySelector('.plot');
    if (!plot) return;
    plot._emK = k0;
    if (plot._emBound) return;
    plot._emBound = true;
    const parts = () => ({ tip: this.shadowRoot.querySelector('.tip'), cur: this.shadowRoot.querySelector('#cur'), dots: this.shadowRoot.querySelector('#dots') });
    const move = (ev) => {
      const k = plot._emK, { tip, cur, dots } = parts();
      if (!k || !tip || !cur || !dots) return;
      const ax = this._cfg.apex, tt = ax.tooltip || {}, en = Array.isArray(tt.enabledOnSeries) ? new Set(tt.enabledOnSeries) : null;
      const xfmt = evalFn((tt.x || {}).formatter), xformat = (tt.x || {}).format;
      const r = plot.getBoundingClientRect(); const px = ev.clientX - r.left;
      if (px < k.x0 - 4 || px > k.x1 + 4) return;
      const t = k.vs + ((px - k.x0) / (k.x1 - k.x0)) * (k.ve - k.vs);
      // points (columns, or markers without a line) count when the cursor is within half the distance to their neighbour
      const span = k.ve - k.vs, vi = (d) => (k.stack[d.i] ? 3 : 1);
      const near = (d, at) => {
        const arr = (k.stack[d.i] || d.pts).filter((p) => p[1] !== null); if (!arr.length) return null;
        const j = lowerBound(arr, at), a0 = arr[j - 1], a1 = arr[j];
        const c = [a0, a1].filter(Boolean).sort((p, q) => Math.abs(p[0] - at) - Math.abs(q[0] - at))[0];
        const gap = a0 && a1 ? a1[0] - a0[0] : arr.length > 1 ? Math.abs(arr[1][0] - arr[0][0]) : span;
        return Math.abs(c[0] - at) <= Math.max(gap / 2, span / 60) ? c : null;
      };
      const pointsOnly = (d) => k.heat || k.typeOf(d) === 'column' || (k.typeOf(d) === 'line' && k.swOf(d) === 0);
      // snap the cursor to a point of the first series drawn as points (columns, markers), then of the others
      const order = [...k.vis].sort((a, b) => (pointsOnly(a) ? 0 : 1) - (pointsOnly(b) ? 0 : 1));
      let snap = t;
      for (const d of order) { const c = near(d, t); if (c && (pointsOnly(d) || Math.abs(c[0] - t) <= span / 60)) { snap = c[0]; break; } }
      const rows = [];
      let dotHtml = k.vis.some((d) => k.typeOf(d) === 'column') && fxOn(this._cfg, 'hover') ? `<rect x="${(k.X(snap) - k.slot * 0.42).toFixed(1)}" y="${k.y0}" width="${(k.slot * 0.84).toFixed(1)}" height="${k.y1 - k.y0}" rx="4" style="fill:var(--em-fg)" opacity=".09"/>` : '';
      for (const d of k.vis) {
        if (en && !en.has(d.i)) continue;
        const all = k.stack[d.i] || d.pts; if (!all.length) continue;
        let v = null;
        if (d.s._bool || (!pointsOnly(d) && k.curveOf(d) === 'stepline')) {
          // a step holds its value until the next point
          const q = all[lowerBound(all, snap + 1) - 1]; v = q && q[1] !== null ? q[vi(d)] : null;
        } else if (!pointsOnly(d)) {
          // a line or area: the value on the curve, between its two points (none outside the data)
          const arr = all.filter((p) => p[1] !== null), j = lowerBound(arr, snap), p0 = arr[j - 1], p1 = arr[j];
          if (p1 && p1[0] === snap) v = p1[vi(d)];
          else if (p0 && p1) v = p0[vi(d)] + ((p1[vi(d)] - p0[vi(d)]) * (snap - p0[0])) / (p1[0] - p0[0]);
        } else { const c = near(d, snap); v = c ? c[vi(d)] : null; }
        // a series without a value here is left out, instead of a row with a dash
        if (v === null || !isFinite(v)) continue;
        const shown = k.stack[d.i] ? (all.find((p) => p[0] === snap) || [0, v])[1] : v;
        rows.push(`<div class="r"><i style="background:${this._color(d.s.color)}"></i><span>${esc(d.s.name || d.s.entity || '')}</span><b>${esc(this._val(d.s, shown))}</b></div>`);
        if (k.typeOf(d) !== 'column' && !k.heat) { const y = k.axisOf(d.s).Y(v); dotHtml += `<circle cx="${k.X(snap).toFixed(1)}" cy="${y.toFixed(1)}" r="4" style="fill:${this._color(d.s.color)};stroke:var(--em-bg)" stroke-width="2"/>`; }
      }
      if (rows.length && (k.solarRanges || []).some(([s0, s1]) => snap >= s0 && snap < s1)) {
        rows.push(`<div class="r"><i style="background:${SOLAR_COL}"></i><span>${esc(SOLAR_TXT[this._lang.slice(0, 2)] || SOLAR_TXT.en)}</span><b>${esc(this._t.on)}</b></div>`);
      }
      if (!rows.length) { tip.style.opacity = 0; dots.innerHTML = ''; return; }
      const title = xfmt ? xfmt(snap, k.fake, k.fake) : fmtDate(snap, xformat || (k.span > 40 * DAY ? 'd. MMM yyyy' : 'ddd d/M HH:mm'), this._lang);
      tip.innerHTML = `${title ? `<div class="t">${esc(title)}</div>` : ''}${rows.join('')}`;
      tip.style.opacity = 1;
      const tw = tip.offsetWidth, x = k.X(snap);
      tip.style.left = `${Math.max(0, Math.min(r.width - tw, x > (k.x0 + k.x1) / 2 ? x - tw - 14 : x + 14))}px`;
      cur.setAttribute('transform', `translate(${x.toFixed(1)},0)`); cur.style.opacity = 1; dots.innerHTML = dotHtml;
      this._hover = true; this._sendCursor(snap);
    };
    const leave = () => { const { tip, cur, dots } = parts(); if (tip) tip.style.opacity = 0; if (cur) cur.style.opacity = 0; if (dots) dots.innerHTML = ''; this._hover = false; this._sendCursor(null); };
    plot.addEventListener('pointermove', move); plot.addEventListener('pointerdown', move);
    plot.addEventListener('pointerleave', leave); plot.addEventListener('pointercancel', leave);
  }
}

/* ---------- template card: config-template-card replacement ---------- */
// direct eval inside a sloppy function: the completion value of the last statement is returned, like config-template-card
const EVAL_VARS = new Function('states', 'hass', 'user', 'vars', '__code', 'return eval(__code);');
const IDENT = /^[A-Za-z_$][\w$]*$/;
const runExpr = (code, vars, hass) => {
  const named = Object.keys(vars).filter((k) => IDENT.test(k) && !['states', 'hass', 'user', 'vars'].includes(k)).map((k) => `var ${k} = vars[${JSON.stringify(k)}];`).join('');
  return EVAL_VARS(hass.states, hass, hass.user, vars, `${named}\n${code}`);
};
const evalVariables = (variables, hass) => {
  const vars = Array.isArray(variables) ? [] : {};
  if (Array.isArray(variables)) variables.forEach((code, i) => { vars[i] = runExpr(String(code), vars, hass); });
  else for (const [k, code] of Object.entries(variables || {})) vars[k] = typeof code === 'string' ? runExpr(code, vars, hass) : code;
  return vars;
};
const resolveTemplates = (node, vars, hass) => {
  if (typeof node === 'string') {
    if (!node.includes('${')) return node;
    const s = node.trim();
    if (s.startsWith('${') && s.endsWith('}') && s.indexOf('${', 2) < 0) return runExpr(s.slice(2, -1), vars, hass);
    return node.replace(/\$\{[^}]+\}/g, (m) => { const v = runExpr(m.slice(2, -1), vars, hass); return v === undefined || v === null ? '' : String(v); });
  }
  if (Array.isArray(node)) return node.map((x) => resolveTemplates(x, vars, hass));
  if (isObj(node)) { const o = {}; for (const [k, v] of Object.entries(node)) o[k] = resolveTemplates(v, vars, hass); return o; }
  return node;
};
class EmTemplateCard extends HTMLElement {
  setConfig(c) { if (!c || !c.card) throw new Error('card missing'); this._c = c; this._key = null; if (this._h) this._update(); }
  set hass(h) {
    const p = this._h; this._h = h; if (!this._c) return;
    const ents = (this._c.entities || []).filter((e) => typeof e === 'string');
    if (!p || this._key === null || ents.some((e) => p.states[e] !== h.states[e])) this._update();
    else if (this._el) this._el.hass = h;
  }
  async _update() {
    const run = (this._run = (this._run || 0) + 1);
    let cfg;
    try { cfg = resolveTemplates(this._c.card, evalVariables(this._c.variables, this._h), this._h); }
    catch (e) { console.error('em-template-card', e); this.textContent = `em-template-card: ${e.message}`; return; }
    const key = JSON.stringify(cfg);
    if (key === this._key && this._el) { this._el.hass = this._h; return; }
    const helpers = window.loadCardHelpers ? await window.loadCardHelpers() : null;
    if (run !== this._run) return;
    this._key = key;
    const el = helpers ? helpers.createCardElement(cfg) : document.createElement('div');
    el.hass = this._h;
    this.replaceChildren(el); this._el = el;
  }
  getCardSize() { return this._el && this._el.getCardSize ? this._el.getCardSize() : 4; }
}

/* ---------- status card: the status entities as a battery gauge, power chips and tiles ---------- */
// battery power (W) below this is the battery's own standby use: shown as idle, not as charging or discharging
const BAT_IDLE_W = 100;
const STATUS_TXT = {
  da: { na: 'Ikke tilgængelig', unknown: 'Ukendt', charging: 'Lader', discharging: 'Aflader', idle: 'I ro', battery: 'Batteri', solar: 'Sol', home: 'Hus', buy: 'Køber', sell: 'Sælger', range: 'rækkevidde' },
  en: { na: 'Unavailable', unknown: 'Unknown', charging: 'Charging', discharging: 'Discharging', idle: 'Idle', battery: 'Battery', solar: 'Solar', home: 'Home', buy: 'Buying', sell: 'Selling', range: 'range' },
  de: { na: 'Nicht verfügbar', unknown: 'Unbekannt', charging: 'Lädt', discharging: 'Entlädt', idle: 'Ruht', battery: 'Batterie', solar: 'Solar', home: 'Haus', buy: 'Bezug', sell: 'Einspeisung', range: 'Reichweite' },
  pl: { na: 'Niedostępne', unknown: 'Nieznany', charging: 'Ładuje', discharging: 'Rozładowuje', idle: 'Spoczynek', battery: 'Bateria', solar: 'Słońce', home: 'Dom', buy: 'Pobór', sell: 'Oddawanie', range: 'zasięg' },
  uk: { na: 'Недоступно', unknown: 'Невідомо', charging: 'Заряджає', discharging: 'Розряджає', idle: 'Спокій', battery: 'Батарея', solar: 'Сонце', home: 'Дім', buy: 'Купівля', sell: 'Продаж', range: 'запас ходу' },
};
const INSIGHT_TXT = {
  da: { cheapest: 'Billigste 3 timer', none: 'ingen planlagt', today: 'I dag', tomorrow: 'I morgen', at: 'kl.', h: 't' },
  en: { cheapest: 'Cheapest 3 hours', none: 'none planned', today: 'Today', tomorrow: 'Tomorrow', at: 'at', h: 'h' },
  de: { cheapest: 'Günstigste 3 Std.', none: 'nichts geplant', today: 'Heute', tomorrow: 'Morgen', at: 'um', h: 'Std.' },
  pl: { cheapest: 'Najtańsze 3 godz.', none: 'nic nie zaplanowano', today: 'Dziś', tomorrow: 'Jutro', at: 'o', h: 'godz.' },
  uk: { cheapest: 'Найдешевші 3 год', none: 'нічого не заплановано', today: 'Сьогодні', tomorrow: 'Завтра', at: 'о', h: 'год' },
};
const STATUS_CSS = `
:host{display:block}
ha-card{padding:12px 12px 10px;box-sizing:border-box;height:100%;overflow:hidden;--em-fg:var(--primary-text-color);--em-fg2:var(--secondary-text-color);--sun:#c98a00;
 --em-surface:color-mix(in srgb,var(--primary-text-color) 5%,transparent);--em-line:color-mix(in srgb,var(--primary-text-color) 9%,transparent);color:var(--em-fg)}
ha-card.ap-night{background:linear-gradient(180deg,#1c1c1e 0%,#0b0b0d 100%);border:1px solid rgba(255,255,255,.06);border-radius:28px;
 --em-fg:#fff;--em-fg2:#8e8e93;--em-surface:rgba(255,255,255,.06);--em-line:rgba(255,255,255,.1);color:#fff}
ha-card.dk,ha-card.ap-night{--sun:#ffd23f}
button{all:unset;box-sizing:border-box;cursor:pointer;-webkit-tap-highlight-color:transparent}
button:focus-visible{outline:2px solid var(--primary-color);outline-offset:2px;border-radius:14px}
.eb{display:flex;justify-content:space-between;gap:10px;font-size:11px;letter-spacing:1.8px;text-transform:uppercase;color:var(--em-fg2);font-weight:600}
.gauge{display:block;margin:0 auto;width:100%;max-width:200px;transition:transform .12s}
.gauge:active{transform:scale(.985)}
.gauge svg{display:block;width:100%;height:auto;overflow:visible}
.gv{font-size:60px;font-weight:200;letter-spacing:-2px;fill:var(--em-fg);font-variant-numeric:tabular-nums}
.gu{font-size:22px;font-weight:300;fill:var(--em-fg2);letter-spacing:0}
.gs{font-size:13px;fill:var(--em-fg2);font-variant-numeric:tabular-nums}
.gl{font-size:10.5px;font-weight:700;letter-spacing:2.2px;fill:var(--em-fg2);text-transform:uppercase}
.glow{animation:em-pulse 2.4s ease-in-out infinite}
@keyframes em-pulse{0%,100%{opacity:.35}50%{opacity:.75}}
.mid{display:flex;flex-direction:column;align-items:center;gap:3px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:4px 12px;border-radius:999px;font-size:13px;font-weight:600;max-width:100%;
 background:color-mix(in srgb,var(--em-fg) 7%,transparent);border:1px solid var(--em-line);transition:background .15s}
.pill:hover{background:color-mix(in srgb,var(--c) 14%,transparent)}
.pill i{width:7px;height:7px;border-radius:50%;background:var(--c);box-shadow:0 0 10px var(--c);flex:0 0 auto}
.pill span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rule{font-size:12px;color:var(--em-fg2);text-align:center;line-height:1.4;padding:2px 8px;border-radius:8px}
.rule:hover{color:var(--em-fg)}
.chips{display:grid;grid-template-columns:repeat(auto-fit,minmax(72px,1fr));gap:6px;margin-top:10px}
.chip{display:flex;flex-direction:column;align-items:center;gap:1px;padding:6px 4px 5px;border-radius:12px;background:var(--em-surface);border:1px solid var(--em-line);min-width:0;transition:background .15s,transform .12s}
.chip:hover{background:color-mix(in srgb,var(--c) 10%,var(--em-surface))}
.chip:active,.tile:active{transform:scale(.97)}
.chip .ic{color:var(--c);--mdc-icon-size:17px;height:19px}
.chip.sun{background:color-mix(in srgb,var(--sun) 15%,var(--em-surface));border-color:color-mix(in srgb,var(--sun) 50%,transparent)}
.chip.sun .ic{animation:em-sunglow 3s ease-in-out infinite}
@keyframes em-sunglow{0%,100%{filter:drop-shadow(0 0 2px var(--sun))}50%{filter:drop-shadow(0 0 9px var(--sun))}}
.chip .v{font-size:13.5px;font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--cv,var(--em-fg))}
.chip .l{font-size:9.5px;letter-spacing:.6px;text-transform:uppercase;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(128px,1fr));gap:6px;margin-top:6px}
.tile{display:flex;flex-direction:column;gap:3px;min-width:0;padding:7px 9px 6px;border-radius:12px;background:var(--em-surface);border:1px solid var(--em-line);position:relative;overflow:hidden;transition:background .15s,transform .12s}
.tile:hover{background:color-mix(in srgb,var(--c) 9%,var(--em-surface))}
.tile .top{display:flex;align-items:center;gap:8px;min-width:0}
.tile .ic{flex:0 0 auto;width:22px;height:22px;border-radius:7px;display:grid;place-items:center;background:color-mix(in srgb,var(--c) 16%,transparent);color:var(--c);--mdc-icon-size:14px}
.tile .n{font-size:11px;line-height:1.25;color:var(--em-fg2);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.tile .v{font-size:16px;font-weight:350;letter-spacing:-.3px;line-height:1.15;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tile .v small{font-size:12px;color:var(--em-fg2);font-weight:400;margin-left:3px;letter-spacing:0}
.tile .v.txt{font-size:13px;font-weight:500;white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.bar{height:4px;border-radius:2px;background:var(--em-line);overflow:hidden}
.bar i{display:block;height:100%;border-radius:2px;background:var(--c)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:6px;margin-top:6px}
.kpi{display:flex;flex-direction:column;gap:1px;min-width:0;padding:6px 9px 6px;border-radius:12px;background:var(--em-surface);border:1px solid var(--em-line);transition:background .15s,transform .12s}
.kpi:hover{background:color-mix(in srgb,var(--c) 9%,var(--em-surface))}
.kpi:active{transform:scale(.97)}
.kpi .l{font-size:9.5px;letter-spacing:.6px;text-transform:uppercase;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi .v{font-size:15px;font-weight:700;color:var(--c);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums;margin-top:2px}
.kpi .v.none{color:var(--em-fg2);font-weight:500}
.kpi .s{font-size:11px;color:var(--em-fg2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.flow{display:block;width:100%;height:30px;overflow:visible}
ha-card{position:relative}
.ac{position:relative;z-index:1}
.aur{position:absolute;left:-20%;right:-20%;top:-35%;height:110%;pointer-events:none;z-index:0;filter:blur(12px);
 background:radial-gradient(40% 50% at 30% 35%,color-mix(in srgb,var(--a1) 12%,transparent),transparent 70%),radial-gradient(35% 45% at 72% 25%,color-mix(in srgb,var(--a2) 10%,transparent),transparent 70%);
 animation:em-aurora 14s ease-in-out infinite alternate}
@keyframes em-aurora{from{transform:translate(-5%,0) rotate(0)}to{transform:translate(5%,4%) rotate(7deg)}}
.lowp{animation:em-lowp 2.4s ease-in-out infinite}
@keyframes em-lowp{0%,100%{opacity:1;stroke-width:14}50%{opacity:.65;stroke-width:16.5}}
.lowhalo{animation:em-lowh 2.4s ease-in-out infinite}
@keyframes em-lowh{0%,100%{opacity:.03}50%{opacity:.3}}
.gv.lowt{fill:#ef4444}
.twk{transform-box:fill-box;transform-origin:center;opacity:0;animation:em-twinkle 2.4s ease-in-out infinite}
@keyframes em-twinkle{0%,100%{opacity:0;transform:scale(.3)}50%{opacity:1;transform:scale(1)}}
.chip.r-home .ic{animation:em-breathe2 var(--spd,3s) ease-in-out infinite}
@keyframes em-breathe2{0%,100%{transform:scale(1)}50%{transform:scale(1.15)}}
.chip.bchg .ic{animation:em-bob 1.6s ease-in-out infinite}
.chip.bdis .ic{animation:em-bob 1.6s ease-in-out infinite reverse}
@keyframes em-bob{0%,100%{transform:translateY(1.5px)}50%{transform:translateY(-2.5px)}}
.kpi{position:relative}
.chip{position:relative}
.coins{position:absolute;left:0;right:0;top:0;height:0;pointer-events:none}
.coins i{position:absolute;top:0;width:12px;height:12px;margin-left:-6px;border-radius:50%;box-sizing:border-box;display:grid;place-items:center;
 background:radial-gradient(circle at 35% 35%,#ffe58a,#f5b70a 70%);border:1px solid #b8860b;font-style:normal;font-size:5.5px;font-weight:800;color:#7a5200;
 opacity:0;animation:em-coinup 2.4s ease-out infinite}
@keyframes em-coinup{0%{transform:translateY(2px) scale(.7);opacity:0}20%{opacity:1}100%{transform:translateY(-26px) scale(1);opacity:0}}
.rays{transform-origin:110px 108px;animation:em-spin 60s linear infinite}
@keyframes em-spin{to{transform:rotate(360deg)}}
.ripple{transform-box:fill-box;transform-origin:center;opacity:0;animation:em-ripple 3.3s ease-out infinite}
@keyframes em-ripple{0%{transform:scale(.85);opacity:.95}75%{opacity:.6}100%{transform:scale(2);opacity:0}}
.ripin{transform-box:fill-box;transform-origin:center;opacity:0;animation:em-ripin 2.7s ease-in infinite}
@keyframes em-ripin{0%{transform:scale(2);opacity:0}30%{opacity:.9}100%{transform:scale(.8);opacity:0}}
.run{animation:em-run 2.6s linear infinite}
.run.rev{animation-direction:reverse}
@keyframes em-run{to{stroke-dashoffset:-100}}
.off{opacity:.5}
.title{font-size:15px;font-weight:600;margin:0 2px 10px}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
`;
const isBatteryPct = (st) => {
  const a = st.attributes || {};
  return a.unit_of_measurement === '%' && (a.device_class === 'battery' || /batter|soc|state_of_(charge|capacity)|charge$|_level/i.test(st.entity_id));
};
const isPower = (st) => { const a = st.attributes || {}; return a.device_class === 'power' || /^(m|k|M|G)?W$/.test(String(a.unit_of_measurement || '')); };
const watts = (st) => { const v = Number(st.state), u = String((st.attributes || {}).unit_of_measurement || ''); return isFinite(v) ? v * ({ mW: 1e-3, kW: 1e3, MW: 1e6, GW: 1e9 }[u] || 1) : null; };
// a money unit: a currency symbol, kr/zł/Kč/Ft, or an ISO code (DKK, AUD, ...)
const isMoney = (u) => /kr|zł|Kč|Ft|[€£$₴¥₹]|\b[A-Z]{3}\b/.test(String(u || ''));
const powerRole = (st) => {
  const id = `${st.entity_id} ${(st.attributes || {}).friendly_name || ''}`.toLowerCase();
  if (/batter|powerwall|charge_discharge/.test(id)) return 'battery';
  if (/solar|sol|pv|inverter_input|production|produktion/.test(id)) return 'solar';
  if (/grid|net|power_meter|import|export|ams/.test(id)) return 'grid';
  if (/home|house|hus|consumption|forbrug|load/.test(id)) return 'home';
  return 'other';
};
class EmStatusCard extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: 'open' });
    this.shadowRoot.addEventListener('click', (ev) => {
      const el = ev.composedPath().find((n) => n.dataset && n.dataset.k !== undefined);
      const id = el && (this._items || [])[Number(el.dataset.k)];
      if (id) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: id }, bubbles: true, composed: true }));
    });
  }
  static getStubConfig() { return { entities: [] }; }
  setConfig(c) { if (!c || !Array.isArray(c.entities)) throw new Error('entities missing'); this._c = c; this._sig = null; this._sign = null; if (this._h) this._render(); }
  set hass(h) { this._h = h; if (this._c) this._render(); }
  getCardSize() { return 8; }
  getGridOptions() { return { columns: 12, min_columns: 6, rows: 'auto' }; }
  get _lang() { const h = this._h || {}; return (h.locale && h.locale.language) || h.language || 'da'; }
  get _T() { return STATUS_TXT[this._lang.slice(0, 2)] || STATUS_TXT.en; }
  _rows() { return this._c.entities.map((r) => (typeof r === 'string' ? { entity: r } : r)).filter((r) => r && r.entity && this._h.states[r.entity]); }
  _device(id) { const h = this._h, reg = h.entities && h.entities[id], dev = reg && reg.device_id && h.devices && h.devices[reg.device_id]; return dev ? dev.name_by_user || dev.name : null; }
  _name(r, st) {
    if (typeof r.name === 'string') return r.name;
    const fn = (st.attributes && st.attributes.friendly_name) || r.entity, dn = this._device(r.entity);
    // name: {type: entity} = the entity's own name, without the device name in front
    return dn && fn.startsWith(`${dn} `) ? fn.slice(dn.length + 1).replace(/^./, (x) => x.toUpperCase()) : fn;
  }
  _num(v, dp) { return Number(v).toLocaleString(this._lang, { minimumFractionDigits: dp, maximumFractionDigits: dp }); }
  _value(st) {
    const h = this._h, T = this._T, a = st.attributes || {};
    if (st.state === 'unavailable') return { text: T.na, off: true };
    if (st.state === 'unknown') return { text: T.unknown, off: true };
    if (a.device_class === 'timestamp' || (st.entity_id.startsWith('sensor.') && /^\d{4}-\d\d-\d\dT/.test(st.state))) {
      const t = pt(st.state);
      if (isFinite(t)) {
        const diff = (t - Date.now()) / 1000, abs = Math.abs(diff), rtf = new Intl.RelativeTimeFormat(this._lang, { numeric: 'auto' });
        const [n, u] = abs < 3600 ? [diff / 60, 'minute'] : abs < 86400 ? [diff / 3600, 'hour'] : [diff / 86400, 'day'];
        return { text: rtf.format(Math.round(n), u), sub: fmtDate(t, 'd/M HH:mm', this._lang), txt: true };
      }
    }
    const num = Number(st.state);
    if (st.state !== '' && isFinite(num) && !['input_text', 'text', 'select', 'input_select'].includes(st.entity_id.split('.')[0])) {
      const reg = h.entities && h.entities[st.entity_id];
      let dp = reg && reg.display_precision !== undefined && reg.display_precision !== null ? reg.display_precision : undefined;
      if (dp === undefined) dp = Math.abs(num) >= 100 || Number.isInteger(num) ? 0 : Math.abs(num) >= 10 ? 1 : 2;
      return { num, text: this._num(num, dp), unit: a.unit_of_measurement || '' };
    }
    const shown = h.formatEntityState ? h.formatEntityState(st) : st.state;
    return { text: String(shown).split('\n').map((x) => x.trim()).filter(Boolean).join(' · '), txt: true };
  }
  _color(st, v, role) {
    const dc = (st.attributes || {}).device_class, u = String((st.attributes || {}).unit_of_measurement || '');
    if (v.off) return 'var(--disabled-color,#9e9e9e)';
    if (isBatteryPct(st)) return v.num < 20 ? '#ef4444' : v.num < 50 ? '#f5a524' : '#22c55e';
    if (isPower(st)) return { solar: 'var(--sun)', battery: '#22c55e', grid: '#8b5cf6', home: '#38bdf8' }[role || powerRole(st)] || '#f5a524';
    if ((dc === 'energy' || /Wh$/.test(u)) && /solar|_sol/.test(st.entity_id)) return 'var(--sun)';
    if (dc === 'energy' || /Wh$/.test(u)) return '#14b8a6';
    if (dc === 'monetary' || isMoney(u)) return '#22c55e';
    if (dc === 'distance' || /^(km|mi)$/.test(u)) return '#8b5cf6';
    return 'var(--primary-color)';
  }
  _day(t) {
    const I = INSIGHT_TXT[this._lang.slice(0, 2)] || INSIGHT_TXT.en, a = new Date(t), b = new Date(); a.setHours(0, 0, 0, 0); b.setHours(0, 0, 0, 0);
    const n = Math.round((a - b) / DAY);
    if (n === 0) return I.today; if (n === 1) return I.tomorrow;
    const s = new Date(t).toLocaleDateString(this._lang, { weekday: 'long' }); return s.charAt(0).toUpperCase() + s.slice(1);
  }
  /* The plan boxes: what happens next (SPEC reads the integration's plan attributes). */
  _insights(integ) { return SPEC.insights(this, integ); }
  /* The integration entry the rows belong to: its rule and action sensors, if any. */
  _integration(rows) { return findIntegration(this._h, rows.map((r) => r.entity), this._c); }
  /* Whether a positive battery power means discharging: config, else learned from home ≈ solar + battery discharge. */
  _batSign(bp, power) {
    if (this._c.battery_power_invert !== undefined) return this._c.battery_power_invert ? -1 : 1;
    const home = power.find((p) => p.role === 'home'), sol = power.find((p) => p.role === 'solar');
    if (home && sol && home.w !== null && sol.w !== null && Math.abs(bp) >= BAT_IDLE_W) {
      const e1 = Math.abs(home.w - sol.w - bp), e2 = Math.abs(home.w - sol.w + bp);
      if (Math.min(e1, e2) < Math.max(e1, e2) * 0.5) this._sign = e1 <= e2 ? 1 : -1;
    }
    return this._sign || 1;
  }
  connectedCallback() {
    this._ro = this._ro || new ResizeObserver(() => { const w = this.clientWidth; if (w && Math.abs(w - (this._w || 0)) > 4) { this._w = w; this._sig = null; if (this._h && this._c) this._render(); } });
    this._ro.observe(this);
  }
  disconnectedCallback() { if (this._ro) this._ro.disconnect(); }
  /* Dots run between the power chips in the direction the energy flows: sun, battery and grid feed the house,
     the battery and the export. Their number and speed follow the power. */
  _flow(power) {
    const n = power.length, W = (this.clientWidth || 0) - 24;
    if (!fxOn(this._c, 'flow') || n < 2 || W < n * 72 + (n - 1) * 6) return '';
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return '';
    const cw = (W - 6 * (n - 1)) / n, cxOf = (i) => i * (cw + 6) + cw / 2;
    const bat = power.find((p) => p.role === 'battery'), sign = bat ? this._batSign(bat.w || 0, power) : 1;
    const src = [], dst = [];
    power.forEach((p, i) => {
      if (p.w === null) return;
      const w = p.role === 'battery' ? p.w * sign : p.w;
      if (p.role === 'solar') { if (w > 10) src.push({ i, w, c: 'var(--sun)', o: 0 }); }
      else if (p.role === 'battery') { if (w >= BAT_IDLE_W) src.push({ i, w, c: '#22c55e', o: 1 }); else if (w <= -BAT_IDLE_W) dst.push({ i, w: -w, o: 2 }); }
      else if (p.role === 'grid') { if (w > 20) src.push({ i, w, c: '#8b5cf6', o: 2 }); else if (w < -20) dst.push({ i, w: -w, o: 3, exp: true }); }
      else if (w > 10) dst.push({ i, w, o: p.role === 'home' ? 0 : 1 });
    });
    src.sort((a, b) => a.o - b.o); dst.sort((a, b) => a.o - b.o);
    const flows = [];
    for (const s of src) for (const d of dst) {
      if (s.w <= 0) break;
      if (d.w <= 0 || d.i === s.i) continue;
      const amt = Math.min(s.w, d.w); s.w -= amt; d.w -= amt;
      if (amt > 20) flows.push({ from: s.i, to: d.i, w: amt, c: s.c, exp: d.exp });
    }
    if (!flows.length) return '';
    let g = '';
    flows.forEach((f, k) => {
      const xa = cxOf(f.from), xb = cxOf(f.to), dep = 10 + Math.min(12, Math.abs(xb - xa) / 16) + k * 3;
      const d = `M${xa.toFixed(1)},1 C${xa.toFixed(1)},${dep + 6} ${xb.toFixed(1)},${dep + 6} ${xb.toFixed(1)},1`;
      const dots = Math.max(2, Math.min(6, Math.round(f.w / 600) + 1)), dur = Math.round(Math.max(1.2, 3.6 - f.w / 1500) / 0.4) * 0.4;
      g += `<path d="${d}" fill="none" style="stroke:${f.c}" stroke-opacity=".28" stroke-width="1.5" stroke-dasharray="2 3"/>`;
      for (let j = 0; j < dots; j++) g += `<circle r="2.4" style="fill:${f.c}"><animateMotion dur="${dur.toFixed(2)}s" repeatCount="indefinite" begin="-${((dur * j) / dots).toFixed(2)}s" path="${d}"/></circle>`;
    });
    return `<svg class="flow" viewBox="0 0 ${Math.round(W)} 30" width="${Math.round(W)}" height="30" aria-hidden="true">${g}</svg>`;
  }
  _gauge(p, col1, col2, big, unit, sub, label, active, intro, stripe, amb, fx) {
    const cx = 110, cy = 108, r = 84, a0 = (135 * Math.PI) / 180, sweep = (270 * Math.PI) / 180;
    const pnt = (a) => [cx + r * Math.cos(a), cy + r * Math.sin(a)];
    const arc = (f) => { const a1 = a0 + sweep * Math.max(0.001, Math.min(1, f)), [x0, y0] = pnt(a0), [x1, y1] = pnt(a1); return `M${x0.toFixed(1)},${y0.toFixed(1)}A${r},${r} 0 ${sweep * f > Math.PI ? 1 : 0} 1 ${x1.toFixed(1)},${y1.toFixed(1)}`; };
    const f = p === null ? 0 : Math.max(0, Math.min(100, p)) / 100;
    const rc = amb === 'grid' ? '#8b5cf6' : amb === 'sell' ? '#10b981' : '#fb923c';
    // orange is a lighter colour, so it gets less opacity to look as strong as purple and green
    const ro = amb === 'out' ? '.14' : '.22';
    return `<svg viewBox="0 0 220 196" role="img" aria-label="${esc(`${big} ${unit}`)}">
      <defs><linearGradient id="ga" gradientUnits="userSpaceOnUse" x1="30" y1="170" x2="190" y2="40"><stop offset="0" stop-color="${col1}"/><stop offset="1" stop-color="${col2}"/></linearGradient>
      <radialGradient id="gb" cx="50%" cy="50%" r="50%"><stop offset="0" stop-color="${col2}" stop-opacity=".16"/><stop offset="1" stop-color="${col2}" stop-opacity="0"/></radialGradient>
      <filter id="gf" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="6"/></filter>
      <mask id="gm"><path d="${arc(1)}" pathLength="100" fill="none" stroke="#fff" stroke-width="14" stroke-linecap="round" stroke-dasharray="${(f * 100).toFixed(2)} 100"/></mask>${['out', 'sell', 'grid'].includes(amb) ? `<radialGradient id="rg"><stop offset="0" stop-color="${rc}" stop-opacity="0"/><stop offset=".3" stop-color="${rc}" stop-opacity="0"/><stop offset=".72" stop-color="${rc}" stop-opacity="${ro}"/><stop offset="1" stop-color="${rc}" stop-opacity="0"/></radialGradient>` : ''}</defs>
      <circle cx="${cx}" cy="${cy}" r="62" fill="url(#gb)"/>
      ${amb === 'sun' ? `<g class="rays" opacity=".22"><radialGradient id="sg" gradientUnits="userSpaceOnUse" cx="${cx}" cy="${cy}" r="68"><stop offset=".55" style="stop-color:var(--sun)" stop-opacity="1"/><stop offset=".8" style="stop-color:var(--sun)" stop-opacity=".45"/><stop offset="1" style="stop-color:var(--sun)" stop-opacity="0"/></radialGradient>${Array.from({ length: 12 }, (_, i) => { const an = (i * 30 * Math.PI) / 180; return `<line x1="${(cx + 40 * Math.cos(an)).toFixed(1)}" y1="${(cy + 40 * Math.sin(an)).toFixed(1)}" x2="${(cx + 68 * Math.cos(an)).toFixed(1)}" y2="${(cy + 68 * Math.sin(an)).toFixed(1)}" style="stroke:url(#sg)" stroke-width="3" stroke-linecap="round"/>`; }).join('')}</g>` : ''}
      ${['out', 'sell', 'grid'].includes(amb) ? [0, 1, 2].map((j) => `<circle class="${amb === 'grid' ? 'ripin' : 'ripple'}" cx="${cx}" cy="${cy}" r="42" style="fill:url(#rg);animation-delay:${(j * (amb === 'sell' ? 0.75 : amb === 'grid' ? 0.9 : 1.1)).toFixed(2)}s${amb === 'sell' ? ';animation-duration:2.2s' : ''}"/>`).join('') : ''}
      <path d="${arc(1)}" fill="none" style="stroke:var(--em-line)" stroke-width="14" stroke-linecap="round"/>
      ${fx && fx.low ? `<path class="lowhalo" d="${arc(1)}" fill="none" stroke="#ef4444" stroke-width="18" stroke-linecap="round" filter="url(#gf)"/>` : ''}
      ${f > 0 ? `<path class="${active ? 'glow' : ''}${intro ? ' sweep' : ''}" d="${arc(1)}" pathLength="100" stroke-dasharray="${(f * 100).toFixed(2)} 100" fill="none" stroke="url(#ga)" stroke-width="14" stroke-linecap="round" filter="url(#gf)" opacity=".45"/>
      <path class="${intro ? 'sweep' : ''}${fx && fx.low ? ' lowp' : ''}" d="${arc(1)}" pathLength="100" stroke-dasharray="${(f * 100).toFixed(2)} 100" fill="none" stroke="url(#ga)" stroke-width="14" stroke-linecap="round"/>
      ${stripe ? `<path class="run${stripe === 'dis' ? ' rev' : ''}" d="${arc(1)}" pathLength="100" stroke-dasharray="6 94" fill="none" stroke="#fff" stroke-opacity=".7" stroke-width="6" stroke-linecap="round" mask="url(#gm)"/>` : ''}` : ''}
      ${fx && fx.full ? (() => {
        // full: stars twinkle around the end of the arc
        const an = a0 + sweep, ex = cx + r * Math.cos(an), ey = cy + r * Math.sin(an);
        const star = (sx, sy, s) => `M${sx},${sy - s}Q${sx},${sy} ${sx + s},${sy}Q${sx},${sy} ${sx},${sy + s}Q${sx},${sy} ${sx - s},${sy}Q${sx},${sy} ${sx},${sy - s}Z`;
        return [[-12, -10, 4], [8, -16, 3], [14, 2, 3.5], [-4, 14, 2.5], [-18, 6, 2.5]].map(([dx, dy, s], j) => `<path class="twk" d="${star(ex + dx, ey + dy, s)}" style="fill:#ffd23f;animation-delay:${(j * 0.45).toFixed(2)}s"/>`).join('');
      })() : ''}
      <text x="${cx}" y="${cy + 10}" text-anchor="middle" class="gv${fx && fx.low ? ' lowt' : ''}"><tspan class="num">${esc(big)}</tspan><tspan class="gu" dx="3">${esc(unit)}</tspan></text>
      ${sub ? `<text x="${cx}" y="${cy + 34}" text-anchor="middle" class="gs">${esc(sub)}</text>` : ''}
      ${label ? `<text x="${cx}" y="${cy + 80}" text-anchor="middle" class="gl">${esc(label)}</text>` : ''}
    </svg>`;
  }
  _render() {
    const h = this._h, c = this._c, T = this._T;
    const rows = this._rows();
    const integ = this._integration(rows);
    // extra status sensors of the integration that the card does not list itself (insights: false turns them off)
    const more = integ && c.insights !== false
      ? SPEC.extraSensors.map((k) => `sensor.${integ.base}_${k}`).filter((e) => h.states[e] && !rows.some((r) => r.entity === e))
      : [];
    const extra = integ ? [integ.rule, integ.action].filter(Boolean).concat(more).map((e) => h.states[e]) : [];
    const sig = rows.map((r) => h.states[r.entity]).concat(extra, [h.themes && h.themes.darkMode, this._lang]);
    if (this._sig && sig.length === this._sig.length && sig.every((x, i) => x === this._sig[i])) return;
    this._sig = sig;
    const ap = c.appearance === 'night' ? 'night' : 'auto';
    // the sensors the integration names (live: the battery level and the battery power) come before guessing from units and names
    const lv = c.live || {};
    const liveRole = (e) => (e === lv.battery_power ? 'battery' : e === lv.home_power ? 'home' : e === lv.solar_power ? 'solar' : null);
    const heroRow = c.hero === false ? null : rows.find((r) => r.entity === c.hero) || rows.find((r) => lv.soc && r.entity === lv.soc) || rows.find((r) => isBatteryPct(h.states[r.entity]));
    const power = rows.filter((r) => r !== heroRow && isPower(h.states[r.entity])).map((r) => { const st = h.states[r.entity]; return { r, st, w: watts(st), role: liveRole(r.entity) || powerRole(st) }; });
    const rest = rows.filter((r) => r !== heroRow && !power.some((p) => p.r === r));
    rest.unshift(...more.map((e) => ({ entity: e })));
    // the integration's own tiles for now and the next step (insights: false keeps only the card's own entities)
    if (integ && c.insights !== false) SPEC.tiles(this, integ, rest);
    const items = [];
    this._aur = null;
    const reg = (id) => { items.push(id); return items.length - 1; };
    let html = '';
    if (heroRow) {
      const st = h.states[heroRow.entity], v = this._value(st);
      const bat = power.find((p) => p.role === 'battery');
      let label = '', active = false, stripe = '';
      if (bat && bat.w !== null) {
        const dis = bat.w * this._batSign(bat.w, power);
        label = Math.abs(dis) < BAT_IDLE_W ? T.idle : dis > 0 ? T.discharging : T.charging; active = dis <= -BAT_IDLE_W;
        if (fxOn(c, 'stripe')) stripe = dis <= -BAT_IDLE_W ? 'chg' : dis >= BAT_IDLE_W ? 'dis' : '';
      }
      // the sky behind the gauge: sun rays while the sun produces, stars when it is down
      const solarP = power.find((p) => p.role === 'solar'), sunSt = h.states['sun.sun'];
      let amb = '';
      // behind the gauge only while the battery works: pulses go out while it discharges, sun rays while the sun charges it;
      // nothing at rest or while it charges from the grid
      const dirRaw = bat && bat.w !== null ? bat.w * this._batSign(bat.w, power) : 0, dirNow = Math.abs(dirRaw) < BAT_IDLE_W ? 0 : dirRaw;
      // where the energy goes: selling (discharging into the grid) or charging from the grid; without a grid sensor
      // the house use and the sun tell it
      const gridP = power.find((p) => p.role === 'grid'), homeP = power.find((p) => p.role === 'home');
      const gridW = gridP && gridP.w !== null ? gridP.w : null, sunW = solarP && solarP.w !== null ? solarP.w : 0;
      const selling = dirNow > 20 && (gridW !== null ? gridW < -20 : !!homeP && homeP.w !== null && dirNow > homeP.w + 100);
      const fromGrid = dirNow < -20 && (gridW !== null ? gridW > 20 : sunW <= 10);
      if (fxOn(c, 'sky')) amb = selling ? 'sell' : dirNow > 20 ? 'out' : fromGrid ? 'grid' : dirNow < -20 && sunW > 10 ? 'sun' : '';
      if (fxOn(c, 'aurora')) {
        const lowNow = v.num !== undefined && v.num < 15;
        this._aur = lowNow ? ['#ef4444', '#f97316'] : amb === 'sell' ? ['#10b981', '#2ee6c8'] : amb === 'grid' ? ['#8b5cf6', '#38bdf8'] : amb === 'sun' ? ['#facc15', '#fb923c'] : dirNow < -20 ? ['#22c55e', '#38bdf8'] : dirNow > 20 ? ['#fb923c', '#f43f5e'] : ['#64748b', '#38bdf8'];
      }
      const cap = toNum(c.capacity) || (integ && integ.analysis && toNum(integ.analysis.attributes.battery_size)) || toNum(((rows.map((r) => h.states[r.entity]).find((s) => s.attributes && s.attributes.battery_size)) || { attributes: {} }).attributes.battery_size);
      const range = rest.map((r) => h.states[r.entity]).find((s) => /^(km|mi)$/.test(String((s.attributes || {}).unit_of_measurement || '')) && isFinite(Number(s.state)));
      const sub = v.num === undefined ? '' : cap ? `${this._num((v.num / 100) * cap, 1)} kWh` : range ? `≈ ${this._num(Number(range.state), 0)} ${range.attributes.unit_of_measurement} ${T.range}` : '';
      const low = v.num !== undefined && v.num < 20;
      const left = c.title || SPEC.title(this, integ, heroRow, st);
      html += `<div class="eb"><span>${esc(left)}</span><span>${esc(integ ? integ.label : '')}</span></div>`;
      html += `<button class="gauge" data-k="${reg(heroRow.entity)}" title="${esc(this._name(heroRow, st))}">${this._gauge(v.num === undefined ? null : v.num, low ? '#f97316' : '#34d399', low ? '#ef4444' : '#60a5fa', v.num === undefined ? v.text : this._num(v.num, 0), v.num === undefined ? '' : v.unit, sub, label, active, false, stripe, amb, { on: c.effects !== false, low: fxOn(c, 'low') && v.num !== undefined && v.num < 15, full: fxOn(c, 'full') && v.num !== undefined && v.num >= 99 })}</button>`;
    } else if (c.title) html += `<div class="title">${esc(c.title)}</div>`;
    if (integ && (integ.action || integ.rule)) {
      html += '<div class="mid">';
      if (integ.action) {
        const st = h.states[integ.action], raw = String(st.state);
        let text = h.formatEntityState ? h.formatEntityState(st) : raw;
        // an untranslated enum state (discharge_allowed) is shown as words
        if (text === raw && raw.includes('_')) text = raw.replace(/_/g, ' ').replace(/^./, (x) => x.toUpperCase());
        const col = /solar/.test(raw) ? '#f5a524' : /force_charge|^charge|grid_charge/.test(raw) ? '#38bdf8' : /force_discharge|sell/.test(raw) ? '#fb923c' : /discharge/.test(raw) ? '#22c55e' : /stop|idle|off/.test(raw) ? '#9ca3af' : 'var(--primary-color)';
        html += `<button class="pill" data-k="${reg(integ.action)}" style="--c:${col}"><i></i><span>${esc(text)}</span></button>`;
      }
      if (integ.rule) {
        const txt = String(h.states[integ.rule].state || '').split('\n').map((x) => x.trim()).filter(Boolean).join(' · ');
        if (txt) html += `<button class="rule" data-k="${reg(integ.rule)}">${esc(txt)}</button>`;
      }
      html += '</div>';
    }
    if (power.length) {
      html += `<div class="chips">${power.map((p) => {
        const sign = p.role === 'battery' ? this._batSign(p.w || 0, power) : 1, w = p.w === null ? null : p.w * sign;
        let lab = this._name(p.r, p.st), cv = '', sunny = false;
        if (p.role === 'battery' && w !== null) { lab = Math.abs(w) < BAT_IDLE_W ? T.battery : w > 0 ? T.discharging : T.charging; cv = w <= -BAT_IDLE_W ? '#38bdf8' : w >= BAT_IDLE_W ? '#fb923c' : ''; }
        // the sun stands out while it produces: yellow value, tinted chip and a soft pulsing glow
        else if (p.role === 'solar') { lab = T.solar; sunny = w !== null && w > 10; cv = 'var(--sun)'; }
        else if (p.role === 'home') lab = T.home;
        else if (p.role === 'grid' && w !== null) { lab = w >= 0 ? T.buy : T.sell; cv = w < -50 ? '#22c55e' : ''; }
        // selling: coins rise above the Selling chip
        const coins = p.role === 'grid' && w !== null && w < -50 && fxOn(c, 'coins') ? `<span class="coins">${[[35, 0], [50, 0.8], [65, 1.6]].map(([l, dl]) => `<i style="left:${l}%;animation-delay:${dl}s"></i>`).join('')}</span>` : '';
        const val = w === null ? this._value(p.st).text : `${this._num(Math.abs(w) / 1000, 2)} kW`;
        const motion = !fxOn(c, 'icons') ? '' : ` r-${p.role}${p.role === 'battery' && w !== null ? (w <= -BAT_IDLE_W ? ' bchg' : w >= BAT_IDLE_W ? ' bdis' : '') : ''}`;
        const spd = Math.round(Math.max(1.2, Math.min(4, 4 - Math.abs(w || 0) / 800)) * 2) / 2;
        return `<button class="chip${sunny ? ' sun' : ''}${motion}" data-k="${reg(p.r.entity)}" style="--c:${this._color(p.st, {}, p.role)}${cv ? `;--cv:${cv}` : ''};--spd:${spd.toFixed(2)}s" title="${esc(this._name(p.r, p.st))}"><div class="ic"><ha-state-icon data-i="${items.length - 1}"></ha-state-icon></div><div class="v">${esc(val)}</div><div class="l">${esc(lab)}</div>${coins}</button>`;
      }).join('')}</div>`;
      html += this._flow(power);
    }
    // the plan boxes sit under the plan chart; plan_boxes: true shows them here as well
    if (integ && c.plan_boxes === true) {
      const ins = this._insights(integ);
      if (ins.length) html += `<div class="kpis">${ins.map((x) => `<button class="kpi" data-k="${reg(x.e)}" style="--c:${x.c}"><div class="l">${esc(x.l)}</div><div class="v${x.v === '–' ? ' none' : ''}">${esc(x.v)}</div><div class="s">${esc(x.s)}</div></button>`).join('')}</div>`;
    }
    if (rest.length) {
      html += `<div class="tiles">${rest.map((r) => {
        if (r.virtual) {
          const k = reg(r.entity), bar = r.num !== undefined ? `<div class="bar"><i style="width:${Math.max(0, Math.min(100, r.num))}%"></i></div>` : '';
          return `<button class="tile${r.text === '–' ? ' off' : ''}" data-k="${k}" style="--c:${r.col}" title="${esc(r.name)}">
          <div class="top"><div class="ic"><ha-icon icon="${esc(r.icon)}"></ha-icon></div><div class="n">${esc(r.name)}</div></div>
          <div class="v${r.txt ? ' txt' : ''}">${esc(r.text)}${r.unit ? `<small>${esc(r.unit)}</small>` : ''}</div>${r.sub ? `<div class="n">${esc(r.sub)}</div>` : ''}${bar}</button>`;
        }
        const st = h.states[r.entity], v = this._value(st), col = this._color(st, v), k = reg(r.entity);
        const bar = v.num !== undefined && v.unit === '%' ? `<div class="bar"><i style="width:${Math.max(0, Math.min(100, v.num))}%"></i></div>` : '';
        return `<button class="tile${v.off ? ' off' : ''}" data-k="${k}" style="--c:${col}" title="${esc(this._name(r, st))}">
          <div class="top"><div class="ic"><ha-state-icon data-i="${k}"></ha-state-icon></div><div class="n">${esc(this._name(r, st))}</div></div>
          <div class="v${v.txt || v.off ? ' txt' : ''}">${esc(v.text)}${v.unit ? `<small>${esc(v.unit)}</small>` : ''}</div>${v.sub ? `<div class="n">${esc(v.sub)}</div>` : ''}${bar}</button>`;
      }).join('')}</div>`;
    }
    this._items = items;
    renderInto(this.shadowRoot, `<style>${STATUS_CSS}</style><ha-card class="ap-${ap}${h.themes && h.themes.darkMode ? ' dk' : ''}">${this._aur ? `<div class="aur" style="--a1:${this._aur[0]};--a2:${this._aur[1]}"></div>` : ''}<div class="ac">${html}</div></ha-card>`);
    this._introDone = true;
    this.shadowRoot.querySelectorAll('ha-state-icon').forEach((el) => { const st = h.states[items[Number(el.dataset.i)]]; if (el.hass !== h) el.hass = h; if (el.stateObj !== st) el.stateObj = st; });
  }
}

/* ---------- demo card: shows a card with made-up states, for the debug tab ---------- */
class EmDemoCard extends HTMLElement {
  setConfig(c) { if (!c || !c.card) throw new Error('card missing'); this._c = c; }
  set hass(h) { this._h = h; this._update(); }
  async _update() {
    const minute = Math.floor(Date.now() / 6e4);
    if (!this._fake || this._at !== minute) { this._fake = SPEC.demo.states(this._c.scenario || 'solar'); this._at = minute; }
    const tick = Math.floor(Date.now() / 5000);
    if (this._tick !== tick || !this._live) { this._tick = tick; this._live = SPEC.demo.live(this._fake, this._c.scenario || 'solar', tick); }
    const hh = Object.assign({}, this._h, { states: Object.assign({}, this._h.states, this._fake, this._live) });
    // the demo entities have no recorder history: made-up history instead
    // the demo entities have no translations: their enum states in Danish
    hh.formatEntityState = (st, ...rest) => (st && String(st.entity_id).includes('_demo_') && SPEC.demo.statesDa[st.state] ? SPEC.demo.statesDa[st.state] : this._h.formatEntityState ? this._h.formatEntityState(st, ...rest) : st.state);
    hh.callWS = async (msg) => (msg && msg.type === 'history/history_during_period' && (msg.entity_ids || []).every((e) => e.includes('_demo_')) ? SPEC.demo.history(msg) : this._h.callWS(msg));
    if (!this._el) {
      if (!this._making) this._making = (window.loadCardHelpers ? window.loadCardHelpers() : Promise.resolve(null)).then((helpers) => {
        this._el = helpers ? helpers.createCardElement(Object.assign({}, this._c.card, { effects_off: demoFxOff() })) : document.createElement('div'); this.replaceChildren(this._el);
      });
      await this._making;
    }
    this._el.hass = hh;
  }
  connectedCallback() {
    this._timer = setInterval(() => { if (this._h) this._update(); }, 5000);
    // the effects panel changed: build the card again, so the start-up effects play once more as well
    this._onFx = () => { this._el = null; this._making = null; if (this._h) this._update(); };
    window.addEventListener(fxEvent(), this._onFx);
  }
  disconnectedCallback() { clearInterval(this._timer); window.removeEventListener(fxEvent(), this._onFx); }
  getCardSize() { return this._el && this._el.getCardSize ? this._el.getCardSize() : 6; }
}
/* The effects switched off on the debug tab (kept in this browser), and the event that tells the demo cards. */
const fxStore = () => `${SPEC.prefix}-demo-effects-off`;
const fxEvent = () => `${SPEC.prefix}-effects-changed`;
const demoFxOff = () => { try { return JSON.parse((typeof localStorage !== 'undefined' && localStorage.getItem(fxStore())) || '[]'); } catch (e) { return []; } };
const PANEL_CSS = `
:host{display:block}
ha-card{padding:8px 10px}
.hd{font-size:11px;font-weight:600;letter-spacing:1.6px;text-transform:uppercase;color:var(--secondary-text-color)}
.sub{font-size:13px;color:var(--secondary-text-color);margin:6px 0 10px}
.row{display:flex;flex-wrap:wrap;gap:6px}
.act{margin-top:10px}
button{all:unset;cursor:pointer;display:inline-flex;align-items:center;gap:7px;padding:4px 11px 4px 8px;border-radius:999px;font-size:12px;
 background:color-mix(in srgb,var(--primary-text-color) 5%,transparent);border:1px solid color-mix(in srgb,var(--primary-text-color) 10%,transparent);
 color:var(--primary-text-color);transition:opacity .15s,background .15s}
button i{width:26px;height:14px;border-radius:7px;background:color-mix(in srgb,var(--primary-text-color) 18%,transparent);position:relative;flex:0 0 auto;transition:background .15s}
button i::after{content:'';position:absolute;top:2px;left:2px;width:10px;height:10px;border-radius:50%;background:#fff;transition:transform .15s}
button[aria-pressed=true] i{background:var(--primary-color)}
button[aria-pressed=true] i::after{transform:translateX(12px)}
button[aria-pressed=false]{opacity:.6}
.sp{flex:1 1 auto}
button.lnk{background:none;border:none;color:var(--primary-color);font-weight:600;padding:4px 6px}
.act button{font-weight:600;padding:4px 12px}
button:focus-visible{outline:2px solid var(--primary-color)}
`;
class EmEffectsPanel extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: 'open' });
    this.shadowRoot.addEventListener('click', (ev) => {
      const el = ev.composedPath().find((n) => n.dataset && n.dataset.fx !== undefined);
      if (!el) return;
      const k = el.dataset.fx, keys = this._keys();
      let off = demoFxOff();
      if (k === '*on') off = off.filter((x) => !keys.includes(x));
      else if (k === '*off') off = [...new Set([...off, ...keys])];
      else if (k !== '*replay') off = off.includes(k) ? off.filter((x) => x !== k) : [...off, k];
      try { localStorage.setItem(fxStore(), JSON.stringify(off)); } catch (e) { /* private mode: only this page view */ }
      window.dispatchEvent(new CustomEvent(fxEvent()));
    });
    // a switch shared with another section changes there too
    this._onFx = () => this._render();
  }
  connectedCallback() { window.addEventListener(fxEvent(), this._onFx); }
  disconnectedCallback() { window.removeEventListener(fxEvent(), this._onFx); }
  _keys() { const k = (this._c || {}).keys; return Array.isArray(k) && k.length ? k : EFFECTS.map((e) => e[0]); }
  setConfig(c) { this._c = c || {}; this._render(); }
  set hass(h) { const l = String(((h || {}).locale || {}).language || 'da'); this._h = h; if (l !== this._l) { this._l = l; this._render(); } }
  _render() {
    const off = demoFxOff(), labels = new Map(EFFECTS), keys = this._keys().filter((k) => labels.has(k)), T = TXT[(this._l || 'da').slice(0, 2)] || TXT.en;
    this.shadowRoot.innerHTML = `<style>${PANEL_CSS}</style><ha-card><div class="row">${keys.map((k) => `<button data-fx="${k}" aria-pressed="${!off.includes(k)}"><i></i>${esc(labels.get(k))}</button>`).join('')}<span class="sp"></span><button class="lnk" data-fx="*on">${esc(T.all_on)}</button><button class="lnk" data-fx="*off">${esc(T.all_off)}</button>${keys.includes('confetti') ? `<button class="lnk" data-fx="*replay">${esc(T.replay)}</button>` : ''}</div></ha-card>`;
  }
  getCardSize() { return 2; }
  getGridOptions() { return { columns: 'full', rows: 'auto' }; }
}
/* ---------- heading card: a section title in the cards' style (replaces the heading card with card-mod) ---------- */
const HEADING_CSS = `
:host{display:block}
.hd{display:flex;align-items:center;gap:11px;padding:16px 4px 10px;position:relative}
.hd::after{content:'';position:absolute;left:4px;right:4px;bottom:0;height:1px;
 background:linear-gradient(90deg,color-mix(in srgb,var(--primary-color) 55%,transparent),var(--divider-color) 30%,transparent)}
.ic{flex:0 0 auto;width:32px;height:32px;border-radius:11px;display:grid;place-items:center;color:var(--primary-color);
 background:color-mix(in srgb,var(--primary-color) 14%,transparent);--mdc-icon-size:19px}
.t{font-size:20px;font-weight:600;letter-spacing:-.2px;line-height:1.25;color:var(--primary-text-color);min-width:0;overflow-wrap:anywhere}
.subtitle{padding-top:10px}
.subtitle .ic{width:26px;height:26px;border-radius:9px;--mdc-icon-size:15px}
.subtitle .t{font-size:15px;font-weight:500;color:var(--secondary-text-color)}
.subtitle::after{display:none}
`;
class HeadingCard extends HTMLElement {
  constructor() { super(); this.attachShadow({ mode: 'open' }); }
  static getStubConfig() { return { heading: 'Heading', icon: 'mdi:star' }; }
  setConfig(c) { if (!c || c.heading === undefined) throw new Error('heading missing'); this._c = c; this._render(); }
  set hass(h) { this._h = h; }
  _render() {
    const c = this._c, style = c.heading_style === 'subtitle' ? 'subtitle' : 'title';
    renderInto(this.shadowRoot, `<style>${HEADING_CSS}</style><div class="hd ${style}" role="heading" aria-level="${style === 'title' ? 2 : 3}">${c.icon ? `<div class="ic"><ha-icon icon="${esc(c.icon)}"></ha-icon></div>` : ''}<div class="t">${esc(c.heading)}</div></div>`);
  }
  getCardSize() { return 1; }
  getGridOptions() { return { columns: 'full', rows: 'auto' }; }
}

/* ---------- markdown card: Home Assistant's markdown card (templates, sanitising) in the cards' style ---------- */
// injected into the inner ha-markdown's shadow root, the way card-mod did; the content renders even if this fails
const MARKDOWN_CSS = `
table{border-collapse:separate;border-spacing:0 2px;width:100%}
table,th,td{border:none!important}
th,td{padding:6px 9px}
th{text-align:left;font-size:12px;font-weight:600;letter-spacing:.3px;color:var(--secondary-text-color)}
th[align=right],th[style*="text-align: right"],th[style*="text-align:right"]{text-align:right}
th[align=center],th[style*="text-align: center"],th[style*="text-align:center"]{text-align:center}
table tbody tr:not(:only-child):nth-child(odd) td{background:color-mix(in srgb,var(--primary-text-color) 5%,transparent)}
table tbody tr td:first-child{border-radius:9px 0 0 9px}
table tbody tr td:last-child{border-radius:0 9px 9px 0}
details{border-radius:12px;margin:4px 0}
summary{cursor:pointer;list-style:none;padding:7px 10px;border-radius:12px;font-weight:600;
 background:color-mix(in srgb,var(--primary-text-color) 5%,transparent);transition:background .15s}
summary:hover{background:color-mix(in srgb,var(--primary-color) 12%,transparent)}
summary::-webkit-details-marker{display:none}
summary::before{content:'';display:inline-block;width:6px;height:6px;margin:0 10px 2px 2px;border-right:2px solid currentColor;
 border-bottom:2px solid currentColor;transform:rotate(-45deg);transition:transform .15s;opacity:.7}
details[open]>summary::before{transform:rotate(45deg)}
details[open]>summary{background:color-mix(in srgb,var(--primary-color) 10%,transparent)}
details>*:not(summary){margin-left:8px;margin-right:8px}
td details details:not(:only-of-type):nth-of-type(odd){background:color-mix(in srgb,var(--primary-text-color) 6%,transparent);border-radius:10px}
`;
const MARKDOWN_SECTIONS_CSS = `
h4{margin-top:28px;padding-top:14px;border-top:1px solid var(--divider-color)}
`;
class MarkdownCard extends HTMLElement {
  static getStubConfig() { return { content: 'Text' }; }
  setConfig(c) {
    if (!c || c.content === undefined) throw new Error('content missing');
    this._c = c; this._el = null;
    this._making = this._make();
  }
  async _make() {
    const helpers = window.loadCardHelpers ? await window.loadCardHelpers() : null;
    if (!helpers) return;
    const cfg = Object.assign({}, this._c, { type: 'markdown' });
    delete cfg.sections;
    const el = helpers.createCardElement(cfg);
    el.style.setProperty('--markdown-table-border-color', 'transparent');
    this._el = el; this.replaceChildren(el);
    if (this._h) el.hass = this._h;
    this._style(el);
  }
  /* The style goes into the inner ha-markdown's shadow root. The inner card renders ha-markdown only after its template
     result arrives (late after a restart, with a long template) and may render it anew, so the style is added on every
     hass update while it is missing, besides a while of polling after the card is made. The content shows either way. */
  _addStyle(el) {
    try {
      const md = el.shadowRoot && el.shadowRoot.querySelector('ha-markdown');
      if (!md || !md.shadowRoot) return false;
      if (!md.shadowRoot.querySelector('style[data-cards]')) {
        const s = document.createElement('style');
        s.setAttribute('data-cards', '');
        s.textContent = MARKDOWN_CSS + (this._c.sections ? MARKDOWN_SECTIONS_CSS : '') + (SPEC.markdownCss || '');
        md.shadowRoot.appendChild(s);
      }
      return true;
    } catch (e) { return false; /* the content is still shown, only without the extra style */ }
  }
  async _style(el) {
    for (let i = 0; i < 100 && this._el === el; i++) {
      if (this._addStyle(el)) return;
      await new Promise((r) => setTimeout(r, 100));
    }
  }
  set hass(h) { this._h = h; if (this._el) { this._el.hass = h; this._addStyle(this._el); } }
  getCardSize() { return this._el && this._el.getCardSize ? this._el.getCardSize() : 3; }
  getGridOptions() { return this._el && this._el.getGridOptions ? this._el.getGridOptions() : { columns: 12, rows: 'auto' }; }
}

/* ---------- progress card: the progress of a running job (e.g. a simulation), in the cards' style ---------- */
const PROGRESS_CSS = `
:host{display:block}
ha-card{padding:12px 14px;cursor:pointer;--em-fg:var(--primary-text-color);--em-fg2:var(--secondary-text-color)}
.row{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:8px}
.n{font-size:11px;font-weight:600;letter-spacing:1.4px;text-transform:uppercase;color:var(--em-fg2);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.v{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--em-fg)}
.idle .v{color:var(--em-fg2);font-weight:500}
.track{height:10px;border-radius:6px;background:color-mix(in srgb,var(--primary-text-color) 9%,transparent);overflow:hidden}
.fill{height:100%;border-radius:6px;background:linear-gradient(90deg,var(--primary-color),color-mix(in srgb,var(--primary-color) 55%,#38bdf8));
 transition:width .6s ease;position:relative;overflow:hidden}
.fill.run::after{content:'';position:absolute;inset:0;background:linear-gradient(100deg,transparent 20%,rgba(255,255,255,.45) 50%,transparent 80%);
 transform:translateX(-100%);animation:em-progress 1.8s ease-in-out infinite}
@keyframes em-progress{to{transform:translateX(100%)}}
@media (prefers-reduced-motion:reduce){.fill.run::after{animation:none}}
`;
class ProgressCard extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: 'open' });
    this.shadowRoot.addEventListener('click', () => { const e = (this._c || {}).entity; if (e) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: e }, bubbles: true, composed: true })); });
  }
  static getStubConfig() { return { entity: 'sensor.progress' }; }
  setConfig(c) { if (!c || !c.entity) throw new Error('entity missing'); this._c = c; if (this._h) this._render(); }
  set hass(h) { const p = this._h; this._h = h; if (!this._c) return; if (!p || p.states[this._c.entity] !== h.states[this._c.entity]) this._render(); }
  _render() {
    const c = this._c, h = this._h, st = h.states[c.entity];
    const lang = (h.locale && h.locale.language) || h.language || 'en';
    if (!st) { renderInto(this.shadowRoot, `<style>${PROGRESS_CSS}</style><ha-card class="idle"><div class="row"><div class="n">${esc(c.name || c.entity)}</div><div class="v">–</div></div><div class="track"></div></ha-card>`); return; }
    // active while the status (an attribute or the state) is one of active_state; the state is the progress in %
    const status = c.state_attribute ? (st.attributes || {})[c.state_attribute] : st.state;
    const active = !c.active_state || [].concat(c.active_state).includes(status);
    const v = toNum(st.state), pct = v === null ? 0 : Math.max(0, Math.min(100, v));
    const name = c.name || (st.attributes || {}).friendly_name || c.entity;
    const text = active && v !== null ? `${pct.toLocaleString(lang, { maximumFractionDigits: 0 })} %`
      : h.formatEntityAttributeValue && c.state_attribute ? h.formatEntityAttributeValue(st, c.state_attribute) : String(status === undefined ? '–' : status);
    renderInto(this.shadowRoot, `<style>${PROGRESS_CSS}</style><ha-card class="${active ? 'on' : 'idle'}"><div class="row"><div class="n">${esc(name)}</div><div class="v">${esc(text)}</div></div>`
      + `<div class="track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${active ? pct : 0}"><div class="fill${active && fxOn(c, 'progress') ? ' run' : ''}" style="width:${active ? pct : 0}%"></div></div></ha-card>`);
  }
  getCardSize() { return 1; }
  getGridOptions() { return { columns: 'full', rows: 'auto' }; }
}

/* ---------- the debug tab: a view strategy with every effect and state on demo data ---------- */
const DEBUG_SWITCH = 'input_boolean.dezito_show_debug_button';
const DEBUG_OFF_TXT = {
  da: 'Fanen viser effekter og tilstande med demodata, når {e} er slået til. Genindlæs siden efter at have slået den til.',
  en: 'This tab shows effects and states with demo data while {e} is on. Reload the page after turning it on.',
  de: 'Dieser Tab zeigt Effekte und Zustände mit Demodaten, solange {e} eingeschaltet ist. Lade die Seite nach dem Einschalten neu.',
  pl: 'Ta karta pokazuje efekty i stany na danych demonstracyjnych, gdy {e} jest włączony. Po włączeniu odśwież stronę.',
  uk: 'Ця вкладка показує ефекти й стани на демонстраційних даних, коли {e} увімкнено. Після ввімкнення перезавантажте сторінку.',
};
class EffectsViewStrategy extends HTMLElement {
  static async generate(config, hass) {
    const st = hass && hass.states && hass.states[DEBUG_SWITCH];
    if (st && st.state === 'on') { const v = SPEC.demo.view(); return { type: v.type, max_columns: v.max_columns, sections: v.sections }; }
    const lang = String((hass && hass.locale && hass.locale.language) || 'en').slice(0, 2);
    return { type: 'sections', sections: [{ type: 'grid', cards: [{ type: 'markdown', content: (DEBUG_OFF_TXT[lang] || DEBUG_OFF_TXT.en).replace('{e}', `\`${DEBUG_SWITCH}\``) }] }] };
  }
}
/* ---- end shared ---- */
/* ---- integration ---- */
/* BattMind's own parts: its sensors and plan attributes, the status tiles and plan boxes, the calendar card, and the
   demo data of the debug tab. The Cable Juice Planner copy has its own region here. */
/* Demo: the month's savings so far at time t (from 0 on the 1st, about 2,4 kr a day with a daily rhythm). */
const demoMonthSavings = (t) => { const d = new Date(t), m0 = new Date(d.getFullYear(), d.getMonth(), 1).getTime(), hrs = (t - m0) / H; return Math.round((hrs * 0.1 + 0.6 * Math.sin(((hrs % 24) / 24) * 2 * Math.PI)) * 100) / 100; };
/* Made-up BattMind states for the debug tab: a sunny day (solar) or an evening (night), relative to now. */
const demoStates = (sc) => {
  const now = Date.now(), h0 = Math.floor(now / H) * H, d0 = startOf(now, 'day'), night = sc === 'night', iso = (t) => new Date(t).toISOString();
  const out = {};
  const S = (k, state, attributes) => { const id = `sensor.battmind_demo_${k}`; out[id] = { entity_id: id, state: String(state), attributes: attributes || {}, last_changed: iso(now), last_updated: iso(now), context: { id: 'demo' } }; };
  const price = (t) => {
    const d = new Date(t), hr = d.getHours() + d.getMinutes() / 60, day = Math.floor((t - d0) / DAY);
    const p = 2.1 + 1.3 * Math.exp(-((hr - 8) ** 2) / 4) + 1.9 * Math.exp(-((hr - 18.5) ** 2) / 5) - 0.9 * Math.exp(-((hr - 3) ** 2) / 6) - (day === 1 ? 2.7 : 1.1) * Math.exp(-((hr - 12.5) ** 2) / 5);
    return Math.round(p * 100) / 100;
  };
  const price_chart = [];
  for (let t = d0; t < d0 + 7 * DAY; t += 9e5) price_chart.push({ time: iso(t), buy: price(t), sell: Math.round((price(t) - 0.9) * 100) / 100, forecast: t >= d0 + 2 * DAY });
  const flow = [], charge = [], sale = [], solarOnly = [];
  let lvl = night ? 38 : 63;
  for (let t = h0 - H; t <= h0 + 40 * H; t += H) {
    const hr = new Date(t).getHours();
    flow.push({ hour: iso(t), battery_level: Math.round(lvl) });
    if (t < h0) continue;
    if (hr >= 2 && hr < 5) { charge.push(iso(t)); lvl = Math.min(100, lvl + 15); }
    else if (hr >= 9 && hr < 16) { solarOnly.push(iso(t)); lvl = Math.min(100, lvl + 11); }
    else if (hr >= 18 && hr < 20) { sale.push(iso(t)); lvl = Math.max(10, lvl - 18); }
    else lvl = Math.max(10, lvl - 4);
  }
  const hourly = [];
  for (let t = d0; t < d0 + 3 * DAY; t += H) { const hr = new Date(t).getHours(); hourly.push({ period_start: iso(t), pv_estimate: Math.round(Math.max(0, 4.6 * Math.sin(((hr - 6) / 13) * Math.PI)) * 100) / 100 }); }
  const months = [];
  for (let i = 11; i >= 0; i--) {
    const d = new Date(now); d.setDate(1); d.setMonth(d.getMonth() - i);
    const m = d.getMonth(), sun = Math.max(0, Math.sin(((m - 2) / 7) * Math.PI));
    months.push({ month: `${d.getFullYear()}-${String(m + 1).padStart(2, '0')}`, savings: Math.round(90 + 160 * sun + 25 * Math.sin(m * 1.7)) });
  }
  // daily savings for the calendar: 14 days like BattMind publishes, some losses, a day without a result
  const scores = [];
  for (let i = 13; i >= 0; i--) {
    const dt = new Date(d0); dt.setDate(dt.getDate() - i); const n = Math.round(dt.getTime() / DAY);
    scores.push(Object.assign({ date: `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`, saved: i === 9 ? null : Math.round((5 + 5 * Math.sin(n / 4.3) + 3 * Math.sin(n * 1.7)) * 100) / 100 }, i >= 12 ? { old: true } : {}));
  }
  const pick = (o) => (sc in o ? o[sc] : o.solar);
  S('soc', pick({ solar: 63, night: 38, low: 12, full: 100, gridcharge: 45, sell: 82 }), { unit_of_measurement: '%', device_class: 'battery', friendly_name: 'Batteriniveau' });
  S('battery_power', pick({ solar: -2400, night: 1200, low: 0, full: 0, gridcharge: -3000, sell: 4000 }), { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Batteri effekt' });
  S('home_power', pick({ solar: 850, night: 1650, low: 1400, full: 850, gridcharge: 600, sell: 800 }), { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Husets forbrug' });
  S('solar_power', pick({ solar: 3550, night: 0, low: 0, full: 3550, gridcharge: 0, sell: 0 }), { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Solcelle effekt' });
  S('grid_power', pick({ solar: -300, night: 450, low: 1400, full: -2700, gridcharge: 3600, sell: -3200 }), { unit_of_measurement: 'W', device_class: 'power', friendly_name: 'Net effekt' });
  S('kwh_charged_by_solar', 89.5, { unit_of_measurement: 'kWh', device_class: 'energy', friendly_name: 'kWh ladet af sol' });
  S('price_now', price(now), { unit_of_measurement: 'kr/kWh', friendly_name: 'Elpris nu' });
  S('analysis', demoMonthSavings(now), { unit_of_measurement: 'DKK', device_class: 'monetary', friendly_name: 'Besparelse denne måned', battery_size: 10, months, scores });
  S('battery_level_needed', 77, { unit_of_measurement: '%', friendly_name: 'Behov til næste ladning' });
  S('last_full_charge', iso(now - 26 * H), { device_class: 'timestamp', friendly_name: 'Sidst fuldt opladet' });
  S('current_charging_rule', pick({ solar: 'Kun solcelleladning\n☀️ Lader 2,4 kW', night: 'Afladning tilladt\n🌙 Aflader 1,2 kW', low: 'Lavt batteri\n🪫 Gemmer reserven', full: 'Batteriet er fuldt\n☀️ Sælger overskuddet', gridcharge: 'Billig strøm\n🔌 Lader 3,0 kW fra nettet', sell: 'Høj pris\n💰 Sælger 3,2 kW til nettet' }), { friendly_name: 'Nuværende lade regel' });
  S('powerwall_action', pick({ solar: 'force_solar_only_charging', night: 'discharge_allowed', low: 'battery_stopped', full: 'discharge_allowed', gridcharge: 'force_charge', sell: 'force_discharge' }), { device_class: 'enum', friendly_name: 'Handling', price_chart, battery_level_flow: flow, charge_timestamps: charge, force_discharge_timestamps: sale, force_solar_only_charging_timestamps: solarOnly });
  S('solar_forecast', 'ok', { friendly_name: 'Solprognose', detailedHourly: hourly });
  return out;
};
/* The power values of a demo scenario with a small, smooth variation (they change every 5 seconds). */
const demoLive = (base, sc, tick) => {
  const out = {}, n = (k) => Math.sin(tick * 1.3 + k * 2.1);
  const set = (k, v) => { const id = `sensor.battmind_demo_${k}`, b = base[id]; if (b) out[id] = Object.assign({}, b, { state: String(Math.round(v)) }); };
  if (sc === 'night') { set('battery_power', 1200 + 150 * n(1)); set('home_power', 1650 + 150 * n(1) + 80 * n(2)); set('grid_power', 450 + 80 * n(2)); }
  else if (sc === 'low') { set('home_power', 1400 + 150 * n(1)); set('grid_power', 1400 + 150 * n(1)); }
  else if (sc === 'gridcharge') { set('battery_power', -(3000 + 150 * n(1))); set('home_power', 600 + 100 * n(2)); set('grid_power', 3600 + 150 * n(1) + 100 * n(2)); }
  else if (sc === 'sell') { set('battery_power', 4000 + 150 * n(1)); set('home_power', 800 + 100 * n(2)); set('grid_power', -(3200 + 150 * n(1) - 100 * n(2))); }
  else if (sc === 'full') { set('solar_power', 3550 + 300 * n(1)); set('home_power', 850 + 120 * n(2)); set('grid_power', -(2700 + 300 * n(1) - 120 * n(2))); }
  else { set('solar_power', 3550 + 300 * n(1)); set('home_power', 850 + 120 * n(2)); set('battery_power', -(2400 + 200 * n(1) - 80 * n(2))); set('grid_power', -300 - 100 * n(1)); }
  return out;
};
const DEMO_STATES_DA = { force_solar_only_charging: 'Lader kun fra solen', discharge_allowed: 'Afladning tilladt', battery_stopped: 'Batteriet er stoppet', force_charge: 'Lader fra nettet', force_discharge: 'Sælger til nettet' };
/* Recorder history for demo entities: 15-minute points with a daily rhythm. */
const demoHistory = (msg) => {
  const s = new Date(msg.start_time).getTime() / 1000, e = new Date(msg.end_time).getTime() / 1000, out = {};
  for (const id of msg.entity_ids || []) {
    const pts = [];
    for (let t = s; t <= e; t += 900) {
      const hr = new Date(t * 1000).getHours();
      if (/_analysis$/.test(id)) { pts.push({ s: String(demoMonthSavings(t * 1000)), lu: t }); continue; }
      const v = /soc/.test(id) ? 50 + 35 * Math.sin(((t / 3600 - 6) / 24) * 2 * Math.PI) : 600 + 500 * Math.max(0, Math.sin(((hr - 6) / 12) * Math.PI)) + 250 * Math.sin(t / 2000);
      pts.push({ s: String(Math.round(v)), lu: t });
    }
    out[id] = pts;
  }
  return out;
};
/* ---------- calendar card: a value per day as a calendar, a column per week (Monday first) ---------- */
const CAL_CSS = `
.calw{overflow-x:auto;padding:6px 0 2px}
.calw svg{display:block}
.cal{cursor:pointer}
.wd,.mo{fill:var(--em-fg2);font-size:9.5px}
.calf{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;font-size:11.5px;color:var(--em-fg2);margin-top:6px}
.calf b{color:var(--em-fg);font-weight:600}
.lgd{display:inline-flex;align-items:center;gap:3px;margin-left:auto}
.lgd i{width:10px;height:10px;border-radius:2px;display:inline-block}
`;
class EmCalendarCard extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: 'open' });
    this.shadowRoot.addEventListener('click', () => { const e = (this._c || {}).entity; if (e) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: e }, bubbles: true, composed: true })); });
  }
  static getStubConfig() { return { entity: 'sensor.battmind_analysis', attribute: 'scores', value_key: 'saved', unit: ' kr' }; }
  setConfig(c) { if (!c || !c.entity) throw new Error('entity missing'); this._c = c; this._render(); }
  set hass(h) {
    const p = this._h; this._h = h; if (!this._c) return;
    // also redrawn on a new day (the current week) and a language change
    const W = zoneWall(Date.now(), (h.config || {}).time_zone), day = `${W.y}-${W.m}-${W.d}`, lang = (h.locale && h.locale.language) || h.language;
    if (!p || p.states[this._c.entity] !== h.states[this._c.entity] || !!(p.themes || {}).darkMode !== !!(h.themes || {}).darkMode || day !== this._day || lang !== this._lng) { this._day = day; this._lng = lang; this._render(); }
  }
  getCardSize() { return 4; }
  getGridOptions() { return { columns: 12, min_columns: 6, rows: 'auto' }; }
  _render() {
    const c = this._c, h = this._h; if (!c || !h) return;
    const lang = (h.locale && h.locale.language) || h.language || 'da', L = LTXT[lang.slice(0, 2)] || LTXT.en, T = TXT[lang.slice(0, 2)] || TXT.en;
    const st = h.states[c.entity], rows = (st && st.attributes && st.attributes[c.attribute || 'scores']) || [];
    const dk = c.date_key || 'date', vk = c.value_key || 'saved', unit = c.unit !== undefined ? c.unit : '', dec = c.decimals !== undefined ? c.decimals : 2;
    const fmt = (v) => `${Number(v).toLocaleString(lang, { minimumFractionDigits: dec, maximumFractionDigits: dec })}${unit}`;
    // the days are calendar dates in Home Assistant's time zone (the browser's zone only without one). A day is a number of
    // UTC days, so a DST change does not move a day, and labels are formatted in UTC for the same reason
    const tz = (h.config || {}).time_zone, W = zoneWall(Date.now(), tz), todayN = Date.UTC(W.y, W.m, W.d) / DAY;
    const keyOf = (n) => { const d = new Date(n * DAY); return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}-${String(d.getUTCDate()).padStart(2, '0')}`; };
    const numOf = (k) => { const [y, m, d] = k.split('-').map(Number); return Date.UTC(y, m - 1, d) / DAY; };
    const label = (n, opts) => new Intl.DateTimeFormat(lang, Object.assign({ timeZone: 'UTC' }, opts)).format(new Date(n * DAY + DAY / 2));
    const vals = new Map();
    // a row scored by an older model (old: true) is not comparable: shown faded, left out of the total and the best day
    const old = new Set();
    for (const r of Array.isArray(rows) ? rows : []) {
      const k = r && r[dk] ? String(r[dk]).slice(0, 10) : '';
      if (!/^\d{4}-\d{2}-\d{2}$/.test(k)) continue;
      vals.set(k, toNum(r[vk])); if (r.old) old.add(k);
    }
    let body = `<div class="empty" style="height:80px">${esc(T.nodata)}</div>`;
    if (vals.size) {
      const dates = [...vals.keys()].sort(), first = numOf(dates[0]);
      // the week starts on Monday
      const startN = first - ((new Date(first * DAY).getUTCDay() + 6) % 7);
      const weeks = Math.max(1, Math.floor((todayN - startN) / 7) + 1);
      const nums = [...vals.values()].filter((v) => v !== null);
      const maxP = Math.max(1e-9, ...nums.filter((v) => v > 0)), maxN = Math.max(1e-9, ...nums.filter((v) => v < 0).map((v) => -v));
      const S = 13, G = 3, LW = 18, TH = 16;
      let svg = '';
      for (const r of [0, 2, 4]) svg += `<text x="0" y="${TH + r * (S + G) + 10}" class="wd">${esc(label(startN + r, { weekday: 'narrow' }))}</text>`;
      let lastM = -1;
      for (let w = 0; w < weeks; w++) {
        const wkN = startN + w * 7, month = new Date(wkN * DAY).getUTCMonth();
        if (month !== lastM) { svg += `<text x="${LW + w * (S + G)}" y="10" class="mo">${esc(label(wkN, { month: 'short' }))}</text>`; lastM = month; }
        for (let r = 0; r < 7; r++) {
          const n = wkN + r; if (n > todayN || n < first) continue;
          const k = keyOf(n), has = vals.has(k), v = has ? vals.get(k) : null;
          // green is saved, red is a loss; the stronger the colour, the larger the amount; grey is a day without a result
          const fill = v === null ? 'var(--em-line)' : v >= 0 ? `color-mix(in srgb,#22c55e ${Math.round(18 + (82 * v) / maxP)}%,transparent)` : `color-mix(in srgb,#ef4444 ${Math.round(18 + (82 * -v) / maxN)}%,transparent)`;
          svg += `<rect class="cal" x="${LW + w * (S + G)}" y="${TH + r * (S + G)}" width="${S}" height="${S}" rx="3" style="fill:${fill}"${!has ? ' opacity=".45"' : old.has(k) ? ' opacity=".5"' : ''}><title>${esc(`${label(n, { weekday: 'short', day: 'numeric', month: 'numeric' })}: ${v === null ? '–' : fmt(v)}${old.has(k) ? ` (${L.old})` : ''}`)}</title></rect>`;
        }
      }
      const cur = [...vals.entries()].filter((e) => e[1] !== null && !old.has(e[0]));
      const total = cur.reduce((s, e) => s + e[1], 0), best = [...cur].sort((a, b) => b[1] - a[1])[0];
      const WD = LW + weeks * (S + G), HH = TH + 7 * (S + G);
      body = `<div class="calw"><svg width="${WD}" height="${HH}" viewBox="0 0 ${WD} ${HH}" role="img" aria-label="${esc(c.title || L.cal)}">${svg}</svg></div>`
        + `<div class="calf"><span>${esc(L.totaln.replace('{n}', String(cur.length)))}: <b>${esc(fmt(total))}</b></span>${best ? `<span>${esc(L.best)}: <b>${esc(label(numOf(best[0]), { weekday: 'short', day: 'numeric', month: 'numeric' }))} · ${esc(fmt(best[1]))}</b></span>` : ''}`
        + `<span class="lgd">${esc(L.loss)} <i style="background:#ef4444"></i>&nbsp;${esc(L.less)} <i style="background:color-mix(in srgb,#22c55e 25%,transparent)"></i><i style="background:color-mix(in srgb,#22c55e 60%,transparent)"></i><i style="background:#22c55e"></i> ${esc(L.more)}</span></div>`;
    }
    renderInto(this.shadowRoot, `<style>${CSS}${CAL_CSS}</style><ha-card class="ap-${['glass', 'night'].includes(c.appearance) ? c.appearance : 'auto'}"><div class="hd"><div class="tt">${esc(c.title || L.cal)}</div></div>${body}</ha-card>`);
  }
}

/* Wall-clock parts of an instant in a time zone (Home Assistant's; the browser's when none is given). */
const zoneWall = (t, tz) => {
  const f = new Intl.DateTimeFormat('en-US', { timeZone: tz || undefined, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', weekday: 'short', hour: 'numeric', minute: 'numeric', second: 'numeric' });
  const p = {};
  for (const x of f.formatToParts(new Date(Math.floor(t / 1000) * 1000))) p[x.type] = x.value;
  return { y: +p.year, m: +p.month - 1, d: +p.day, wd: ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].indexOf(p.weekday), h: +p.hour, mi: +p.minute, s: +p.second };
};
const zoneOffset = (t, tz) => { const w = zoneWall(t, tz); return Date.UTC(w.y, w.m, w.d, w.h, w.mi, w.s) - Math.floor(t / 1000) * 1000; };
/* The instant of midnight that starts a calendar day in a time zone (m is 0-11; d may run past the month, as in Date.UTC). */
const zoneMidnight = (y, m, d, tz) => {
  const wall = Date.UTC(y, m, d);
  const first = wall - zoneOffset(wall, tz);
  return wall - zoneOffset(first, tz);
};
const SPEC = {
  prefix: 'battmind',
  domain: 'battmind',
  label: 'BattMind',
  // the rule sensor of an entry (sensor.battmind_current_charging_rule) and the other sensors found from its base
  rule: /^sensor\.battmind.*_current_charging_rule$/,
  ruleSuffix: '_current_charging_rule',
  actions: ['powerwall_action'],
  analysis: 'analysis',
  // the status card adds the analysis sensor (savings this month) when the card does not list it
  extraSensors: ['analysis'],
  // the planned battery level: the plan curve with the plan boxes under it
  planSeries: /battery_level_flow/,
  // the "you are here" marker on a kW axis reads the battery power; on a % axis it says "now"
  livePower: (integ, live) => live.battery_power,
  socLabel: (L) => L.now,
  title: (card, integ, heroRow, st) => (integ ? card._T.home_battery : card._name(heroRow, st)),
  txt: {
    LTXT: {
      da: { old: 'ældre beregning', totaln: 'I alt, {n} dage', less: 'Mindre', more: 'Mere', loss: 'Tab', total: 'I alt', best: 'Bedste dag', cal: 'Besparelse pr. dag' },
      en: { old: 'older model', totaln: 'Total, {n} days', less: 'Less', more: 'More', loss: 'Loss', total: 'Total', best: 'Best day', cal: 'Savings per day' },
      de: { old: 'älteres Modell', totaln: 'Gesamt, {n} Tage', less: 'Weniger', more: 'Mehr', loss: 'Verlust', total: 'Gesamt', best: 'Bester Tag', cal: 'Ersparnis pro Tag' },
      pl: { old: 'starszy model', totaln: 'Razem, {n} dni', less: 'Mniej', more: 'Więcej', loss: 'Strata', total: 'Razem', best: 'Najlepszy dzień', cal: 'Oszczędność na dzień' },
      uk: { old: 'старіша модель', totaln: 'Разом, {n} днів', less: 'Менше', more: 'Більше', loss: 'Втрата', total: 'Разом', best: 'Найкращий день', cal: 'Заощадження за день' },
    },
    STATUS_TXT: {
      da: { home_battery: 'Husbatteri', saved_today: 'Besparelse i dag', saved_week: 'Besparelse i denne uge' },
      en: { home_battery: 'Home battery', saved_today: 'Savings today', saved_week: 'Savings this week' },
      de: { home_battery: 'Hausbatterie', saved_today: 'Ersparnis heute', saved_week: 'Ersparnis diese Woche' },
      pl: { home_battery: 'Magazyn energii', saved_today: 'Oszczędność dziś', saved_week: 'Oszczędność w tym tygodniu' },
      uk: { home_battery: 'Домашня батарея', saved_today: 'Заощадження сьогодні', saved_week: 'Заощадження цього тижня' },
    },
    INSIGHT_TXT: {
      da: { next_charge: 'Næste ladning', next_sale: 'Næste salg', highest: 'Højeste niveau', from_grid: 'fra nettet', min: 'min.', charge_hours: 'timer med ladning', charge_quarters: 'kvarter med ladning', charge_periods: 'perioder med ladning' },
      en: { next_charge: 'Next charge', next_sale: 'Next sale', highest: 'Highest level', from_grid: 'from the grid', min: 'min', charge_hours: 'hours with charging', charge_quarters: 'quarter hours with charging', charge_periods: 'periods with charging' },
      de: { next_charge: 'Nächste Ladung', next_sale: 'Nächster Verkauf', highest: 'Höchster Stand', from_grid: 'aus dem Netz', min: 'Min.', charge_hours: 'Stunden mit Ladung', charge_quarters: 'Viertelstunden mit Ladung', charge_periods: 'Zeiträume mit Ladung' },
      pl: { next_charge: 'Następne ładowanie', next_sale: 'Następna sprzedaż', highest: 'Najwyższy poziom', from_grid: 'z sieci', min: 'min', charge_hours: 'godzin z ładowaniem', charge_quarters: 'kwadransów z ładowaniem', charge_periods: 'okresów z ładowaniem' },
      uk: { next_charge: 'Наступне заряджання', next_sale: 'Наступний продаж', highest: 'Найвищий рівень', from_grid: 'з мережі', min: 'хв', charge_hours: 'годин із заряджанням', charge_quarters: 'чвертей години із заряджанням', charge_periods: 'періодів із заряджанням' },
    },
  },
  /* The hours the plan curve rises without a grid charge: BattMind charges from the grid or from the sun. */
  solarRanges(d, h, vs, ve) {
    const out = [];
    if (!/battery_level_flow/.test(d.s.data_generator || '')) return out;
    const at = ((h.states[d.s.entity] || {}).attributes) || {};
    if (!Array.isArray(at.charge_timestamps)) return out;
    const grid = new Set(at.charge_timestamps.map((x) => Math.floor(pt(x) / H) * H));
    const ps = d.pts.filter((p) => p[1] !== null);
    for (let i = 0; i + 1 < ps.length; i++) {
      const [t0, v0] = ps[i], [t1, v1] = ps[i + 1];
      if (v1 - v0 >= 0.5 && !grid.has(Math.floor(t0 / H) * H) && t1 > vs && t0 < ve) {
        const last = out[out.length - 1];
        if (last && last[1] === t0) last[1] = t1; else out.push([t0, t1]);
      }
    }
    return out;
  },
  /* The plan boxes: what happens next, read from the plan attributes of the integration's sensors. A sale lists the periods
     it sells in: the dearest quarter hours of a sale hour, or whole hours where the price is hourly. Each period lasts as
     long as the price grid at its time (the price_chart rows), the box shows the sum of the periods listed and a gap between
     them is not counted. A charge lists the price periods it charges in (charge_periods: the start and end of each, in the
     price provider's interval) and counts them in that interval: quarter hours on 15 minute prices, hours on hourly prices,
     periods where they differ. A period that has ended is not counted. Without charge_periods it counts the hours of
     charge_timestamps, as before. */
  insights(card, integ) {
    const h = card._h, I = INSIGHT_TXT[card._lang.slice(0, 2)] || INSIGHT_TXT.en, now = Date.now(), lang = card._lang;
    const srcs = [integ.action, integ.rule].filter((e) => e && h.states[e]);
    const attr = (k) => { for (const e of srcs) { const v = h.states[e].attributes[k]; if (v !== undefined && v !== null) return { v, e }; } return { v: undefined, e: srcs[0] }; };
    // "at 18" on the hour, "at 18:15" otherwise
    const at = (t) => `${I.at} ${new Date(t).getMinutes() ? fmtDate(t, 'HH:mm', lang) : fmtDate(t, 'HH', lang)}`.trim();
    const span = (ms) => (ms < H ? `${Math.round(ms / 6e4)} ${I.min}` : `${card._num(ms / H, ms % H ? 1 : 0)} ${I.h}`);
    const dayLow = (t) => { const d = card._day(t); return d === I.today || d === I.tomorrow ? d.toLowerCase() : d; };
    const out = [];
    const pc = attr('price_chart'), rows = Array.isArray(pc.v) ? pc.v : [];
    // the price grid: its times, and the length of the period at a time (up to the next grid time, else from the previous one)
    const times = [...new Set(rows.map((r) => pt(r.time)).filter(isFinite))].sort((a, b) => a - b);
    let minGap = null;
    for (let i = 1; i < times.length; i++) { const d = times[i] - times[i - 1]; if (d > 0 && (minGap === null || d < minGap)) minGap = d; }
    const periodAt = (t) => {
      const i = times.indexOf(t);
      if (i >= 0 && i + 1 < times.length) return times[i + 1] - t;
      if (i > 0) return times[i] - times[i - 1];
      return minGap;
    };
    // the listed times still running or ahead, their first, their number and their summed length (null without a length)
    const listed = (list, lenOf) => {
      const ts = [...new Set((Array.isArray(list) ? list : []).map(pt).filter(isFinite))].sort((a, b) => a - b);
      const ahead = ts.filter((t) => t + (lenOf(t) || 0) > now);
      if (!ahead.length) return null;
      const lens = ahead.map((t) => lenOf(t));
      return { s: ahead[0], n: ahead.length, ms: lens.every((x) => x) ? lens.reduce((s, x) => s + x, 0) : null };
    };
    const cp = attr('charge_periods');
    let ch = attr('charge_timestamps'), b1 = null, chargeUnit = I.charge_hours;
    if (Array.isArray(cp.v)) {
      // the end of each period by its start (an element without a start and an end after it is left out)
      const ends = new Map();
      for (const p of cp.v) { const s = pt(p && p.start), e = pt(p && p.end); if (isFinite(s) && isFinite(e) && e > s) ends.set(s, e); }
      b1 = listed([...ends.keys()], (t) => ends.get(t) - t);
      const lens = [...new Set([...ends].filter(([s, e]) => e > now).map(([s, e]) => e - s))];
      chargeUnit = lens.length === 1 && lens[0] === 15 * 6e4 ? I.charge_quarters : lens.length === 1 && lens[0] === H ? I.charge_hours : I.charge_periods;
      ch = cp;
    } else b1 = listed(ch.v, () => H);
    out.push({ l: I.next_charge, v: b1 ? at(b1.s) : '–', s: b1 ? `${dayLow(b1.s)} · ${b1.n} ${chargeUnit} ${I.from_grid}` : I.none, c: '#38bdf8', e: ch.e, t: b1 ? b1.s : null, kind: 'charge' });
    const fd = attr('force_discharge_timestamps'), b2 = listed(fd.v, periodAt);
    out.push({ l: I.next_sale, v: b2 ? at(b2.s) : '–', s: b2 ? `${dayLow(b2.s)}${b2.ms !== null ? ` · ${span(b2.ms)}` : ''}` : I.none, c: '#fb923c', e: fd.e, t: b2 ? b2.s : null, kind: 'sale' });
    const fl = attr('battery_level_flow');
    let top = null;
    for (const p of Array.isArray(fl.v) ? fl.v : []) { const t = pt(p.hour), v = toNum(p.battery_level); if (isFinite(t) && v !== null && t >= now - H && t <= now + 36 * H && (!top || v > top[1])) top = [t, v]; }
    if (top) out.push({ l: I.highest, v: `${card._num(top[1], 0)} %`, s: `${at(top[0])} ${dayLow(top[0])}`, c: '#22c55e', e: fl.e });
    // the cheapest 3 hours ahead (within 36 h) of the real prices the plan is made on (a forecast is no price to pick by)
    if (rows.length) {
      const m = new Map();
      for (const r of rows) { const t = pt(r.time), b = toNum(r.buy); if (isFinite(t) && b !== null && !r.forecast && !m.has(t)) m.set(t, b); }
      const sorted = [...m.entries()].sort((a, b) => a[0] - b[0]);
      let step = H; for (let i = 1; i < sorted.length; i++) { const d = sorted[i][0] - sorted[i - 1][0]; if (d > 0 && d < step) step = d; }
      const ahead = sorted.filter(([t]) => t + step > now && t < now + 36 * H), k = Math.max(1, Math.round((3 * H) / step));
      let best = null;
      for (let i = 0; i + k <= ahead.length; i++) {
        if (ahead[i + k - 1][0] - ahead[i][0] !== (k - 1) * step) continue;
        const avg = ahead.slice(i, i + k).reduce((s, r) => s + r[1], 0) / k; if (!best || avg < best.avg) best = { s: ahead[i][0], avg };
      }
      const unit = SPEC.currency(card, integ), hm = (t) => fmtDate(t, new Date(t).getMinutes() ? 'HH:mm' : 'HH', lang);
      if (best) out.push({ l: I.cheapest, v: `${hm(best.s)}–${hm(best.s + 3 * H)}`, s: `${dayLow(best.s)} · ${card._num(best.avg, 2)}${unit ? ` ${unit}` : ''}`, c: '#2ee6c8', e: pc.e });
    }
    return out;
  },
  /* The unit of the prices in the cheapest-hours box: the card config's price_unit (e.g. "kr"), per kWh. Nothing is shown
     without it. The cards never read Home Assistant's currency themselves: the dashboard builder writes the unit into the
     card config (BattMind's price unit text, which follows Home Assistant's currency like the rest of its dashboard). */
  currency(card) { const u = card._c && card._c.price_unit; return typeof u === 'string' && u.trim() ? `${u.trim()}/kWh` : ''; },
  /* Savings today and this week from the history of the month's savings. The sensor rises through the month and starts at 0
     on the 1st. A reset is the first value from the 1st on that drops, or is 0 (a month total of 0 or less last month too).
     Midnight, Monday and the 1st are in Home Assistant's time zone. The history is read once a day, and again every five
     minutes while no reset is seen on the 1st (or in a week that began last month) and after a failed read. A missing history,
     or a reset that is not in it, gives null (shown as –), never a guess. */
  savings(card, integ) {
    const h = card._h, id = `sensor.${integ.base}_${SPEC.analysis}`, st = h.states[id], cur = st ? toNum(st.state) : null;
    const tz = (h.config || {}).time_zone, now = Date.now();
    const W = zoneWall(now, tz);
    const d0 = zoneMidnight(W.y, W.m, W.d, tz), w0 = zoneMidnight(W.y, W.m, W.d - ((W.wd + 6) % 7), tz), m0 = zoneMidnight(W.y, W.m, 1, tz);
    const key = `${id}|${d0}`;
    const stale = !card._sv || card._sv.key !== key || ((card._sv.failed || card._sv.pending) && now - card._sv.at >= 5 * 6e4);
    if (stale && !card._svBusy && h.callWS) {
      card._svBusy = true;
      const done = (sv) => { card._sv = Object.assign({ key, at: Date.now() }, sv); card._svBusy = false; card._sig = null; if (card._h && card._c) card._render(); };
      h.callWS({ type: 'history/history_during_period', start_time: new Date(w0 - H).toISOString(), end_time: new Date(now).toISOString(), entity_ids: [id], minimal_response: true, no_attributes: true, significant_changes_only: false })
        .then((r) => {
          const pts = ((r || {})[id] || []).map((p) => [Number(p.lu !== undefined ? p.lu : p.lc) * 1000, toNum(p.s)]).filter((p) => isFinite(p[0]) && p[1] !== null).sort((a, b) => a[0] - b[0]);
          const at = (t) => { let v = null; for (const p of pts) { if (p[0] <= t) v = p[1]; else break; } return v; };
          const reset = pts.some((p, i) => p[0] >= m0 && (Math.abs(p[1]) < 0.005 || (i > 0 && p[1] < pts[i - 1][1])));
          const monthBase = (t) => (t === m0 ? (reset ? 0 : null) : at(t));
          let weekBase, carry;
          if (w0 >= m0) { weekBase = monthBase(w0); carry = 0; }
          else { const prevEnd = at(m0 - 1), wb = at(w0); weekBase = reset ? 0 : null; carry = reset && prevEnd !== null && wb !== null ? prevEnd - wb : null; }
          done({ dayBase: monthBase(d0), weekBase, carry, pending: (d0 === m0 || w0 < m0) && !reset });
        })
        .catch(() => done({ dayBase: null, weekBase: null, carry: null, failed: true }));
    }
    const sv = card._sv && card._sv.key === key ? card._sv : null;
    if (!sv || cur === null) return { today: null, week: null };
    return { today: sv.dayBase === null ? null : cur - sv.dayBase, week: sv.weekBase === null || sv.carry === null ? null : cur - sv.weekBase + sv.carry };
  },
  /* The status tiles: the savings today and this week next to this month, and the next planned charge or sale. The
     needed level, the last full charge and the solar kWh counter give way to them. */
  tiles(card, integ, rest) {
    const h = card._h, T = card._T;
      const ins = card._insights(integ);
      const drop = ['battery_level_needed', 'last_full_charge'].concat(['kwh_charged_by_solar']).map((k) => `sensor.${integ.base}_${k}`);
      for (let i = rest.length - 1; i >= 0; i--) if (drop.includes(rest[i].entity)) rest.splice(i, 1);
      const an = `sensor.${integ.base}_analysis`, ai = rest.findIndex((r) => r.entity === an), month = ai >= 0 ? rest.splice(ai, 1) : [];
      const sv = SPEC.savings(card, integ), unit = ((h.states[an] || {}).attributes || {}).unit_of_measurement || '';
      const virt = [['today', T.saved_today, 'mdi:piggy-bank-outline'], ['week', T.saved_week, 'mdi:calendar-week']].map(([k, name, icon]) => {
        const v = sv ? sv[k] : null;
        return { virtual: true, entity: an, name, icon, text: v === null ? '–' : card._num(v, 2), unit: v === null ? '' : unit, col: v !== null && v < 0 ? '#ef4444' : '#22c55e' };
      });
      const nx = ins.filter((x) => (x.kind === 'charge' || x.kind === 'sale') && x.t).sort((a, b) => a.t - b.t)[0] || ins.find((x) => x.kind === 'charge');
      const plan = nx ? [{ virtual: true, entity: nx.e, name: nx.l, icon: nx.kind === 'sale' ? 'mdi:cash-fast' : 'mdi:battery-clock-outline', text: nx.v, sub: nx.s, col: nx.c, txt: true }] : [];
      rest.unshift(...virt, ...month, ...plan);
  },
  demo: { states: demoStates, live: demoLive, history: demoHistory, statesDa: DEMO_STATES_DA, view: () => demoView() },
  elements: [['battmind-calendar-card', EmCalendarCard]],
  cards: [
    { type: 'battmind-chart-card', name: 'BattMind chart', description: 'Charts in the style of BattMind (apexcharts-card compatible configuration).' },
    { type: 'battmind-status-card', name: 'BattMind status', description: 'Battery gauge, effects and tiles for BattMind.' },
    { type: 'battmind-calendar-card', name: 'BattMind calendar', description: 'One value per day (for example savings) as a calendar with a column per week.' },
  ],
};
const demoView = () => {
  const A = 'sensor.battmind_demo_powerwall_action', N = 'sensor.battmind_demo_analysis';
  const rows = ['soc', 'battery_power', 'home_power', 'solar_power', 'grid_power', 'kwh_charged_by_solar', 'price_now', 'analysis'].map((k) => `sensor.battmind_demo_${k}`);
  const heading = (t, icon) => ({ type: 'heading', heading: t, icon });
  const note = (t) => ({ type: 'markdown', content: t });
  const demo = (scenario, card) => ({ type: 'custom:battmind-demo-card', scenario, card, grid_options: { columns: 'full' } });
  const band = (attr) => `const hrs = new Set((entity.attributes.${attr} || []).map(t => { const d = new Date(t); d.setMinutes(0, 0, 0); return d.getTime(); })); return (entity.attributes.price_chart || []).map(r => { const t = new Date(r.time).getTime(), d = new Date(t); d.setMinutes(0, 0, 0); return [t, hrs.has(d.getTime()) ? 1 : 0]; });`;
  const price = { type: 'custom:battmind-chart-card', header: { show: true, title: 'Elpris · gnister, bobler, regn og sol' }, graph_span: '72h', span: { start: 'day' }, now: { show: true }, experimental: { brush: true }, brush: { selection_span: '71h' },
    yaxis: [{ id: 'price', decimals: 1, apex_config: { title: { text: 'kr' } } }, { id: 'solar', opposite: true, min: 0, max: '~6', decimals: 1, apex_config: { title: { text: 'kWh' } } }, { id: 'state', min: 0, max: 1, show: false }],
    apex_config: { chart: { height: '300px' } },
    series: [
      { entity: A, name: 'Købspris', type: 'column', unit: ' kr', float_precision: 2, yaxis_id: 'price', data_generator: 'return (entity.attributes.price_chart || []).map(r => [new Date(r.time).getTime(), r.buy]);',
        color_threshold: [{ value: -1, color: '#0064FF' }, { value: 0.5, color: '#00B496' }, { value: 1.5, color: '#00FF32' }, { value: 2.2, color: '#FFFF00' }, { value: 2.8, color: '#FFA500' }, { value: 3.4, color: '#FF5000' }, { value: 3.9, color: '#C81919' }, { value: 4.3, color: '#C800C8' }] },
      { entity: A, name: 'Salgspris', type: 'area', color: 'white', opacity: 0.25, stroke_width: 0, unit: ' kr', float_precision: 2, yaxis_id: 'price', extend_to: false, data_generator: 'return (entity.attributes.price_chart || []).map(r => [new Date(r.time).getTime(), r.sell]);' },
      { entity: 'sensor.battmind_demo_solar_forecast', name: 'Solprognose', type: 'area', color: 'orange', unit: ' kWh', yaxis_id: 'solar', extend_to: false, data_generator: 'return (entity.attributes.detailedHourly || []).map(r => [new Date(r.period_start).getTime(), r.pv_estimate]);' },
      { entity: A, name: 'Lader', type: 'area', color: '#2ecc71', opacity: 0.22, stroke_width: 0, curve: 'stepline', yaxis_id: 'state', extend_to: false, data_generator: band('charge_timestamps') },
    ] };
  const plan = { type: 'custom:battmind-chart-card', header: { show: true, title: 'Plan · glød og nu-puls' }, graph_span: '36h', span: { start: 'hour' }, now: { show: true },
    yaxis: [{ id: 'soc', min: 0, max: 100, decimals: 0, apex_config: { title: { text: '%' } } }, { id: 'state', min: 0, max: 1, show: false }],
    apex_config: { chart: { height: '240px' } },
    series: [
      { entity: A, name: 'Batteriniveau', type: 'area', color: '#22c55e', opacity: 0.3, curve: 'smooth', unit: ' %', float_precision: 0, yaxis_id: 'soc', extend_to: false, data_generator: 'return (entity.attributes.battery_level_flow || []).map(p => [new Date(p.hour).getTime(), p.battery_level]);' },
      { entity: A, name: 'Lader', type: 'area', color: '#2a8cff', opacity: 0.22, stroke_width: 0, curve: 'stepline', yaxis_id: 'state', extend_to: false, data_generator: band('charge_timestamps') },
      { entity: A, name: 'Sælger', type: 'area', color: '#ff9800', opacity: 0.25, stroke_width: 0, curve: 'stepline', yaxis_id: 'state', extend_to: false, data_generator: band('force_discharge_timestamps') },
    ] };
  const economy = { type: 'custom:battmind-chart-card', header: { show: true, title: 'Besparelse pr. måned · bedste måned glimter' }, graph_span: '365d', span: { end: 'month' }, yaxis: [{ decimals: 0 }],
    apex_config: { chart: { height: '240px' }, xaxis: { labels: { format: 'MMM' } } },
    series: [{ entity: N, name: 'Sparet', type: 'column', color: '#22c55e', unit: ' kr', float_precision: 0, data_generator: "return (entity.attributes.months || []).map(m => [new Date(m.month + '-15T12:00:00').getTime(), m.savings]);" }] };
  const whatIf = { type: 'custom:battmind-chart-card', header: { show: true, title: 'What-if · tilbagebetaling pulserer' }, graph_span: '12d', span: { start: 'day' }, yaxis: [{ decimals: 0 }],
    apex_config: { chart: { height: '240px' }, markers: { size: 0, discrete: [{ seriesIndex: 1, dataPointIndex: 7, fillColor: '#388e3c', strokeColor: '#ffffff', size: 6 }] },
      xaxis: { tickAmount: 12, labels: { formatter: "EVAL:function(v,t,o){var m=o&&o.w?o.w.globals.minX:0;return Math.round((t-m)/864e5)+' år';}" } },
      tooltip: { x: { formatter: "EVAL:function(v,o){var m=o&&o.w?o.w.globals.minX:0;return Math.round((v-m)/864e5)+' år';}" } } },
    series: [
      { entity: N, name: 'Uden batteri', type: 'line', curve: 'straight', color: '#9e9e9e', stroke_dash: 6, unit: ' kr', float_precision: 0, extend_to: false, data_generator: 'return [0,1,2,3,4,5,6,7,8,9,10,11,12].map(y => [start.getTime() + y * 864e5, y * 9000]);' },
      { entity: N, name: 'Med batteri', type: 'line', curve: 'straight', color: '#03a9f4', unit: ' kr', float_precision: 0, extend_to: false, data_generator: 'return [0,1,2,3,4,5,6,7,8,9,10,11,12].map(y => [start.getTime() + y * 864e5, 45000 + y * 2000]);' },
    ] };
  const status = { type: 'custom:battmind-status-card', entities: rows };
  const fcast = (k) => `const h0 = Math.floor(start.getTime() / 36e5); return Array.from({ length: 144 }, (_, i) => { const h = h0 + i, b = 2.2 + 0.9 * Math.sin(h / 3.8) + 0.4 * Math.sin(h / 11); `
    + (k ? `/* h.d${k} */ return [h * 36e5, Math.round((b + ${k} * 0.09 * Math.sin(h / 2.1 + ${k}) + (${k} - 4) * 0.04) * 100) / 100];` : 'return [h * 36e5, h * 36e5 <= Date.now() ? Math.round(b * 100) / 100 : null];') + ' });';
  const fan = { type: 'custom:battmind-chart-card', analysis: true, zoom: true, header: { show: true, title: 'Prisprognose · vifte' }, graph_span: '6d', span: { start: 'day', offset: '-2d' }, now: { show: true },
    yaxis: [{ decimals: 1, apex_config: { title: { text: 'kr' } } }], apex_config: { chart: { height: '240px' } },
    series: [{ entity: N, name: 'Faktisk pris', color: 'white', stroke_width: 3, unit: ' kr', float_precision: 2, extend_to: false, data_generator: fcast(0) }]
      .concat([1, 2, 3, 4, 5, 6, 7].map((k) => ({ entity: N, name: `${k} ${k === 1 ? 'dag' : 'dage'} før`, color: '#38bdf8', stroke_width: 1.5, unit: ' kr', float_precision: 2, extend_to: false, data_generator: fcast(k) }))) };
  const kwX = "EVAL:function (_value, timestamp) { const b = new Date(); b.setHours(0, 0, 0, 0); return ((timestamp - b.getTime()) / 36e6).toFixed(1) + ' kW'; }";
  const here = { type: 'custom:battmind-chart-card', analysis: true, live: { battery_power: 'sensor.battmind_demo_battery_power' }, header: { show: true, title: 'Virkningsgrad efter effekt · du er her' }, graph_span: '100h', span: { start: 'day' }, now: { show: false },
    yaxis: [{ min: 80, max: 100, decimals: 0, apex_config: { title: { text: '%' } } }], apex_config: { chart: { height: '220px' }, markers: { size: 4 }, xaxis: { labels: { formatter: kwX } }, tooltip: { x: { formatter: kwX.replace('_value, timestamp', 'timestamp') } } },
    series: [{ entity: N, name: 'Opladning', type: 'line', color: '#22c55e', unit: ' %', float_precision: 1, extend_to: false,
      data_generator: 'const b = new Date(); b.setHours(0, 0, 0, 0); return [[0.5, 89], [1, 92.5], [2, 94.6], [3, 95.2], [4, 94.8], [5, 94.1], [7, 92.8], [9, 91.2]].map(([kw, e]) => [b.getTime() + kw * 36e6, e]);' }] };
  const monthly = (a, b, k) => `const d = new Date(); return Array.from({ length: 24 }, (_, i) => { const m = new Date(d.getFullYear(), d.getMonth() - 23 + i, 15, 12), n = m.getFullYear() * 12 + m.getMonth(); return [m.getTime(), Math.round(${a} + ${b} * Math.sin(n / 1.9 + ${k}) + (i > 11 ? ${a} * 0.15 : 0))]; });`;
  const yearAgo = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Besparelse pr. måned · sidste år og nøgletal' }, graph_span: '400d', span: { end: 'month' }, stacked: true, yaxis: [{ decimals: 0, apex_config: { title: { text: 'kr' } } }],
    apex_config: { chart: { height: '240px' }, xaxis: { labels: { format: 'MMM' } } },
    series: [
      { entity: N, name: 'Brugt i huset', type: 'column', color: '#22c55e', unit: ' kr', float_precision: 0, data_generator: monthly(160, 90, 0) },
      { entity: N, name: 'Solgt', type: 'column', color: '#10b981', unit: ' kr', float_precision: 0, data_generator: monthly(60, 40, 1.3) },
    ] };
  const errDay = (k) => `const d0 = new Date(); d0.setHours(12, 0, 0, 0); return Array.from({ length: 30 }, (_, i) => { const t = d0.getTime() - (29 - i) * 864e5, n = Math.round(t / 864e5); /* d.d${k} */ return [t, Math.round(Math.sin(n / 3 + ${k}) * ${(0.05 + k * 0.05).toFixed(2)} * 100) / 100]; });`;
  const heatDemo = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Prognosefejl · varmekort' }, graph_span: '31d', span: { end: 'day' }, yaxis: [{ decimals: 2 }],
    apex_config: { chart: { height: '230px' }, markers: { size: 3 } },
    series: [1, 2, 3, 4, 5, 6, 7].map((k) => ({ entity: N, name: `${k} ${k === 1 ? 'dag' : 'dage'} før`, color: PALETTE[k % PALETTE.length], unit: ' kr', float_precision: 2, extend_to: false, data_generator: errDay(k) })) };
  const tempX = "EVAL:function (value) { const b = new Date(); b.setHours(0, 0, 0, 0); return Math.round((value - b.getTime()) / 3600000 - 30) + ' °C'; }";
  const trendDemo = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Målinger efter temperatur · tendens' }, graph_span: '70h', span: { start: 'day' }, now: { show: false },
    yaxis: [{ decimals: 1, apex_config: { title: { text: 'km/kWh' } } }], apex_config: { chart: { height: '220px' }, markers: { size: [4] }, xaxis: { labels: { formatter: tempX } }, tooltip: { x: { formatter: tempX } } },
    series: [{ entity: N, name: 'Målinger', type: 'line', color: '#38bdf8', stroke_width: 0, unit: ' km/kWh', float_precision: 1, extend_to: false,
      data_generator: 'const b = new Date(); b.setHours(0, 0, 0, 0); return Array.from({ length: 40 }, (_, i) => { const temp = -8 + (i * 7.3) % 32; return [b.getTime() + (temp + 30) * 36e5, Math.round((4.2 + temp * 0.07 + Math.sin(i * 2.7) * 0.5) * 100) / 100]; }).sort((x, y) => x[0] - y[0]);' }] };
  const projDemo = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Batterikapacitet · fremskrivning' }, graph_span: '730d', span: { end: 'month' }, yaxis: [{ decimals: 1, apex_config: { title: { text: 'kWh' } } }],
    apex_config: { chart: { height: '220px' }, markers: { size: 4 }, xaxis: { labels: { format: 'MMM yy' } } },
    series: [{ entity: N, name: 'Kapacitet', type: 'line', color: '#22c55e', unit: ' kWh', float_precision: 1, extend_to: false,
      data_generator: '/* capacity */ const d = new Date(); return Array.from({ length: 22 }, (_, i) => { const m = new Date(d.getFullYear(), d.getMonth() - 22 + i, 15, 12); return [m.getTime(), Math.round((75 - i * 0.25 + Math.sin(i * 1.9) * 0.3) * 10) / 10]; });' }] };
  const hist = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Historik · levende prik, top og bund' }, graph_span: '48h', now: { show: false },
    yaxis: [{ id: 'u0', min: 0, max: 100, apex_config: { title: { text: '%' } } }], apex_config: { chart: { height: '200px' } },
    series: [{ entity: 'sensor.battmind_demo_soc', name: 'Batteriniveau', history: true, unit: ' %', float_precision: 0, yaxis_id: 'u0', type: 'area', curve: 'stepline', extend_to: 'now', opacity: 0.3, stroke_width: 2, color: '#22c55e' }] };
  const timeline = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Batteriniveau · nat' }, graph_span: '96h', now: { show: false },
    yaxis: [{ min: 0, max: 100, decimals: 0, apex_config: { title: { text: '%' } } }], apex_config: { chart: { height: '200px' } },
    series: [{ entity: N, name: 'Batteriniveau', type: 'area', color: '#22c55e', opacity: 0.3, curve: 'smooth', unit: ' %', float_precision: 0, extend_to: false,
      data_generator: 'const h0 = Math.floor(start.getTime() / 36e5); return Array.from({ length: 97 }, (_, i) => { const h = h0 + i, hr = new Date(h * 36e5).getHours(); return [h * 36e5, Math.round(60 + 25 * Math.sin(((hr - 3) / 24) * 2 * Math.PI) + 6 * Math.sin(h / 7))]; });' }] };
  const record = Object.assign({}, economy, { header: { show: true, title: 'Rekordmåned · konfetti' }, series: [Object.assign({}, economy.series[0], { name: 'Sparet',
    data_generator: "const ms = entity.attributes.months || [], best = Math.max(...ms.map(m => m.savings)); return ms.map((m, i) => [new Date(m.month + '-15T12:00:00').getTime(), i === ms.length - 1 ? best + 60 : m.savings]);" })] });
  const panel = (keys) => ({ type: 'custom:battmind-effects-panel', keys, grid_options: { columns: 'full' } });
  // analysis demos: values computed from the hour or day number, so they stay the same when the card redraws
  const daily = (k, a, b) => `const d0 = new Date(); d0.setHours(0, 0, 0, 0); return Array.from({ length: 14 }, (_, i) => { const t = d0.getTime() - (13 - i) * 864e5, n = Math.round(t / 864e5); return [t, Math.round((${a} + ${b} * Math.abs(Math.sin(n * ${k}))) * 10) / 10]; });`;
  const sources = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Energi pr. dag · gennemsnit' }, graph_span: '14d', span: { end: 'day' }, stacked: true, yaxis: [{ decimals: 0, apex_config: { title: { text: 'kWh' } } }],
    apex_config: { chart: { height: '240px' }, xaxis: { labels: { format: 'd/M' } } },
    series: [
      { entity: N, name: 'Sol', type: 'column', color: '#f5c518', unit: ' kWh', float_precision: 1, data_generator: daily(1.7, 3, 6) },
      { entity: N, name: 'Batteri', type: 'column', color: '#22c55e', unit: ' kWh', float_precision: 1, data_generator: daily(0.9, 2, 3) },
      { entity: N, name: 'Net', type: 'column', color: '#8b5cf6', unit: ' kWh', float_precision: 1, data_generator: daily(2.3, 1, 4) },
    ] };
  const hourly = (expr) => `const h0 = Math.floor(start.getTime() / 36e5); return Array.from({ length: 72 }, (_, i) => { const h = h0 + i; return [h * 36e5, Math.round((${expr}) * 100) / 100]; });`;
  const error = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Prisprognosens fejl · flade mod nul' }, graph_span: '72h', span: { end: 'hour' }, yaxis: [{ decimals: 1, apex_config: { title: { text: 'kr' } } }],
    apex_config: { chart: { height: '220px' } },
    series: [{ entity: N, name: 'Fejl', type: 'line', color: '#38bdf8', unit: ' kr', float_precision: 2, extend_to: false, data_generator: hourly('Math.sin(h / 7) * 0.4 + Math.sin(h / 2.3) * 0.12') }] };
  const usage = { type: 'custom:battmind-chart-card', analysis: true, header: { show: true, title: 'Forbrug pr. time · top og bund' }, graph_span: '72h', span: { end: 'hour' }, yaxis: [{ min: 0, decimals: 1, apex_config: { title: { text: 'kWh' } } }],
    apex_config: { chart: { height: '220px' } },
    series: [{ entity: N, name: 'Forbrug', type: 'area', color: '#fb923c', opacity: 0.3, unit: ' kWh', float_precision: 2, extend_to: false, data_generator: hourly('0.9 + 0.5 * Math.sin(h / 3.8) + 0.3 * Math.sin(h / 1.7) + 0.15 * Math.sin(h / 0.9)') }] };
  return { type: 'sections', max_columns: 3, sections: [
    { type: 'grid', cards: [heading('Status · solrig dag', 'mdi:white-balance-sunny'), note('Batteriet lader fra solen: solstråler drejer bag måleren, og en lysstribe løber med buen. Lysprikker løber mellem chipsene i strømmens retning, og der stiger mønter op ved Sælger-chippen.'), panel(['sky', 'stripe', 'flow', 'coins', 'icons', 'aurora']), demo('solar', status)] },
    { type: 'grid', cards: [heading('Status · aften', 'mdi:weather-night'), note('Batteriet aflader til huset: orange pulser bølger ud fra måleren, lysstriben løber baglæns, og batteri-ikonet vipper ned.'), panel(['sky', 'stripe', 'flow', 'icons', 'aurora']), demo('night', status)] },
    { type: 'grid', cards: [heading('Status · lader fra nettet', 'mdi:transmission-tower-import'), note('Billig strøm: lilla pulser trækker sig ind mod måleren, og nordlyset bliver lilla. Lysprikker løber fra Køber-chippen til batteriet.'), panel(['sky', 'stripe', 'flow', 'icons', 'aurora']), demo('gridcharge', status)] },
    { type: 'grid', cards: [heading('Status · sælger til nettet', 'mdi:transmission-tower-export'), note('Høj pris: grønne pulser bølger hurtigt ud fra måleren, nordlyset bliver grønt og turkis, og der stiger mønter op ved Sælger-chippen.'), panel(['sky', 'stripe', 'flow', 'coins', 'icons', 'aurora']), demo('sell', status)] },
    { type: 'grid', cards: [heading('Status · lavt batteri', 'mdi:battery-alert-variant-outline'), note('Under 15 % bliver tallet rødt, en rød glorie pulserer om måleren, buen blinker, og nordlyset bliver rødt. Batteriet står i ro, så der er intet bag måleren.'), panel(['low', 'flow', 'icons', 'aurora']), demo('low', status)] },
    { type: 'grid', cards: [heading('Status · fuldt batteri', 'mdi:battery-charging-100'), note('Ved 100 % glimter stjerner ved buens ende, og overskuddet sælges, så mønterne stiger.'), panel(['full', 'coins', 'flow', 'aurora']), demo('full', status)] },
    { type: 'grid', cards: [heading('Plan', 'mdi:timeline-clock'), note('Kurven bliver solgul, hvor solen lader batteriet, og der stiger solgløder fra den. Batteriniveauet gløder, og en prik pulserer ved nu.'), panel(['sunsparks', 'planglow', 'nowdot', 'legendpulse']), demo('solar', plan)] },
    { type: 'grid', cards: [heading('Historik', 'mdi:history'), note('Analyse-sidernes historikgrafer: seneste værdi har en levende prik, og kurvens højeste og laveste punkt får en åndende prik med værdien.'), panel(['livedot', 'peaks']), demo('solar', hist)] },
    { type: 'grid', column_span: 2, cards: [heading('Analyse · overblik', 'mdi:chart-timeline-variant-shimmer'), note('Kun på analyse-siderne. Prisprognosen viser de 7 prognoser som én vifte fra laveste til højeste i stedet for 7 linjer; holder du musen over, ser du stadig hver prognose. Den kan zoomes med 1 dag / 2 dage / 3 dage / Alt, ligesom alle grafer med en tidsakse over 30 timer (længere grafer med 7/14/30 dage eller 3/6/12 mdr.). Grafer med effekt eller temperatur på x-aksen får en "du er her"-markør med den aktuelle værdi (batteriets effekt nu, dagens udetemperatur). Månedssøjler får samme måned sidste år som en stiplet kontur, og over søjlegraferne står et nøgletal pr. serie: seneste hele periode, ændringen fra perioden før og en minigraf. Den igangværende måned vises kun som "i gang".'), panel(['fan', 'youhere', 'ghost', 'kpitiles']), demo('solar', fan), demo('solar', here), demo('solar', yearAgo)] },
    { type: 'grid', column_span: 2, cards: [heading('Analyse · kalender, nat og weekend', 'mdi:calendar-month-outline'), note('Besparelsen pr. dag vises som en kalender med en kolonne pr. uge: grøn er sparet, rød er tab, og jo stærkere farve, jo større beløb; grå er en dag uden resultat. BattMind udgiver de seneste 14 dage; dage beregnet med en ældre model vises svagere og tælles ikke med i summen eller som bedste dag. Kalenderen står på BattMinds analyse-side lige under besparelsen pr. måned. Timegrafer får en svag skygge over natten (efter solens op- og nedgang) og dagsgrafer over weekenden. Holder du musen over en graf, viser de andre grafer på siden samme tidspunkt.'), panel(['shade', 'sync']), demo('solar', { type: 'custom:battmind-calendar-card', entity: N, attribute: 'scores', value_key: 'saved', unit: ' kr' }), demo('solar', timeline)] },
    { type: 'grid', column_span: 2, cards: [heading('Analyse · prognoser og målinger', 'mdi:chart-scatter-plot'), note('Kun på analyse-siderne. Prognosefejlen vises som et varmekort med en række pr. prognose (1–7 dage før) og en celle pr. dag; jo stærkere farve, jo større fejl. Holder du musen over, ser du hver prognoses fejl. Punktgrafer med enkelte målinger får en stiplet tendenslinje med spredningen omkring sig og hældningen, fx "≈ +0,07 km/kWh pr. °C"; har grafen allerede en lært kurve, vises kun hældningen. Batterikapaciteten får en tendenslinje og året for 80 % af start, men kun når nedgangen er tydelig; ellers står der "Ingen målbar nedgang endnu".'), panel(['heatmap', 'trend', 'projection']), demo('solar', heatDemo), demo('solar', trendDemo), demo('solar', projDemo)] },
    { type: 'grid', column_span: 2, cards: [heading('Analyse', 'mdi:chart-box-outline'), note('Kun på analyse-siderne. Søjlegrafer får en stiplet gennemsnitslinje med værdien. Kurvens højeste og laveste punkt får en åndende prik med værdien. En kurve, der går både over og under nul, får en flade mod nul-linjen: kraftigere over end under.'), panel(['avgline', 'peaks', 'zerofill']), demo('solar', sources), demo('solar', usage), demo('solar', error)] },
    { type: 'grid', column_span: 2, cards: [heading('Priser og sol', 'mdi:cash-multiple'), note('De billigste 3 timer får et åndende turkis BILLIGST-bånd og de dyreste et rødt DYREST-flimmer. Gnister stiger fra de dyreste timer, bobler i de billigste, grøn regn falder fra negative priser, og solgløder stiger fra solprognosen. Søjlen for lige nu ånder, og søjlen under markøren fremhæves. Zoom med 1 dag / 2 dage / Alt.'), panel(['spotlight', 'particles', 'rain', 'sunsparks', 'nowbar', 'hover', 'legendpulse']), demo('solar', price)] },
    { type: 'grid', cards: [heading('Økonomi og What-if', 'mdi:piggy-bank'), note('Den bedste måned gløder og glimter. Er den aktuelle måned rekord, regner der konfetti, når kortet tegnes (tryk på knappen for at se det igen). Tilbagebetalingspunktet pulserer.'), panel(['best', 'confetti', 'payback']), demo('solar', economy), demo('solar', record), demo('solar', whatIf)] },
  ] };
};

/* the integration's texts join the shared tables */
for (const [name, table] of [['LTXT', LTXT], ['STATUS_TXT', STATUS_TXT], ['INSIGHT_TXT', INSIGHT_TXT]]) {
  for (const [lang, add] of Object.entries(SPEC.txt[name])) table[lang] = Object.assign(table[lang] || {}, add);
}
/* ---- end integration ---- */
/* ---- shared ---- */
const P = SPEC.prefix;
const defs = [[`${P}-chart-card`, EmChartCard], [`${P}-template-card`, EmTemplateCard], [`${P}-status-card`, EmStatusCard], [`${P}-demo-card`, EmDemoCard],
  [`${P}-effects-panel`, EmEffectsPanel], [`${P}-heading-card`, HeadingCard], [`${P}-markdown-card`, MarkdownCard], [`${P}-progress-card`, ProgressCard],
  [`ll-strategy-view-${P}-effects`, EffectsViewStrategy]].concat(SPEC.elements);
for (const [tag, cls] of defs) if (!customElements.get(tag)) customElements.define(tag, cls);
// Home Assistant frontends before 20261028 (Core before 2026.11) could run this module before their scoped registry
// polyfill replaced window.customElements: the elements were then in a registry the dashboard no longer reads, and every
// card showed "Custom element doesn't exist". When the registry is swapped, the elements are defined again in the new
// one; on newer frontends it never is, so the check stops after a minute.
const loadedIn = window.customElements;
if (loadedIn && typeof setInterval === 'function') {
  const until = Date.now() + 60000;
  const registryCheck = setInterval(() => {
    const registry = window.customElements;
    if (registry === loadedIn) { if (Date.now() > until) clearInterval(registryCheck); return; }
    clearInterval(registryCheck);
    // the same constructor: a registry only refuses one it holds itself, and the element keeps working with new and instanceof
    for (const [tag, cls] of defs) {
      try { if (registry && !registry.get(tag)) registry.define(tag, cls); } catch (e) { console.warn(`${P} cards: could not define ${tag} again`, e); }
    }
  }, 100);
  // a timer in Node (the card tests) must not keep the process running
  if (registryCheck && typeof registryCheck.unref === 'function') registryCheck.unref();
}
// the card picker's suggestion for an entity (getEntitySuggestion, Home Assistant 2026.6+): only for a sensor of this
// integration (its entity registry platform); the chart card with the sensor's history for a number, the status card
// for a battery level or a power
const ownSensor = (h, id) => {
  const reg = h && h.entities && h.entities[id], st = h && h.states && h.states[id];
  return reg && reg.platform === SPEC.domain && st && String(id).startsWith('sensor.') ? st : null;
};
const SUGGEST = {
  [`${P}-chart-card`]: (h, id) => {
    const st = ownSensor(h, id), num = st && st.state !== '' && isFinite(Number(st.state));
    return num || (st && (st.attributes || {}).unit_of_measurement !== undefined)
      ? { config: { type: `custom:${P}-chart-card`, graph_span: '24h', series: [{ entity: id, history: true }] } } : null;
  },
  [`${P}-status-card`]: (h, id) => {
    const st = ownSensor(h, id);
    return st && (isBatteryPct(st) || isPower(st)) ? { config: { type: `custom:${P}-status-card`, entities: [id] } } : null;
  },
};
window.customCards = window.customCards || [];
for (const c of SPEC.cards) {
  if (!window.customCards.some((x) => x.type === c.type)) window.customCards.push(SUGGEST[c.type] ? Object.assign({}, c, { getEntitySuggestion: SUGGEST[c.type] }) : c);
}
window[`__${P}Cards`] = { evalVariables, resolveTemplates, fmtDate, parseDur, historyToChart, findIntegration, demoStates: SPEC.demo.states, demoView: SPEC.demo.view, demoHistory: SPEC.demo.history };
console.info(`%c ${SPEC.label.toUpperCase()} CARDS `, 'background:#2a8cff;color:#fff;font-weight:700');
/* ---- end shared ---- */
