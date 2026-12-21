// Shared UI toolkit: safe DOM builder, formatters, toasts, dialogs, status polling.
//
// Rendering safety is enforced here once instead of in every view: el() only ever creates text nodes
// and sets attributes, refuses string event handlers and drops non-http(s) links, so a window title or
// an OpenProject message that reaches the page can never become markup or script.

import { get, truncate } from './api.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
const URL_ATTRS = new Set(['href', 'src', 'action', 'formaction', 'srcset', 'poster', 'data', 'xlink:href']);
const BOOLEAN_ATTRS = new Set(['checked', 'selected', 'disabled', 'hidden', 'readonly', 'required', 'open', 'multiple', 'autofocus', 'inert']);
const VALUE_TAGS = new Set(['input', 'textarea', 'select']);
const ATTR_NAME = /^[A-Za-z_][A-Za-z0-9_:.-]*$/;

// --------------------------------------------------------------------------- safe DOM builder

/** Returns the normalised URL when it is http(s), else null. `#fragment` links are returned as given. */
export function safeHttpUrl(value) {
  if (typeof value !== 'string' || !value) return null;
  if (value.startsWith('#')) return value;
  try {
    const u = new URL(value);
    return u.protocol === 'http:' || u.protocol === 'https:' ? u.href : null;
  } catch {
    return null;
  }
}

/**
 * The one builder of links into OpenProject: `path` ("work_packages/17", "my/access_tokens") under the configured
 * `openproject.base_url`, which may carry a path of its own (an instance served under https://openproject.acme.example/op keeps it).
 * Its query and fragment are dropped. Null unless the base is an http(s) URL.
 */
export function openProjectUrl(base, path) {
  if (!base || typeof base !== 'string') return null;
  let u;
  try {
    u = new URL(base);
  } catch {
    return null;
  }
  if (u.protocol !== 'https:' && u.protocol !== 'http:') return null;
  const tail = String(path || '').replace(/^\/+/, '');
  return safeHttpUrl(`${u.origin}${u.pathname.replace(/\/+$/, '')}/${tail}`);
}

/** A work package in OpenProject (see openProjectUrl), or null. */
export function wpHref(base, wpId) {
  if (wpId === null || wpId === undefined || wpId === '' || wpId === 0) return null;
  return openProjectUrl(base, `work_packages/${encodeURIComponent(String(wpId))}`);
}

function applyAttrs(node, tag, attrs, ns) {
  if (!attrs) return;
  for (const [key, raw] of Object.entries(attrs)) {
    if (raw === undefined || raw === null || raw === false) continue;
    if (!ATTR_NAME.test(key)) throw new TypeError(`invalid attribute name: ${key}`);
    const lower = key.toLowerCase();
    if (lower.startsWith('on')) {
      if (typeof raw !== 'function') throw new TypeError(`${key} must be a function (inline handlers are not allowed)`);
      node.addEventListener(lower.slice(2), raw);
      continue;
    }
    if (key === 'class') {
      const cls = Array.isArray(raw) ? raw.filter(Boolean).join(' ') : String(raw);
      if (cls) node.setAttribute('class', cls);
      continue;
    }
    if (key === 'style' && typeof raw === 'object') {
      for (const [prop, val] of Object.entries(raw)) {
        // CSSOM setProperty wants kebab-case; accept camelCase (marginTop) and custom properties (--x) alike.
        const name = prop.startsWith('--') ? prop : prop.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`);
        if (val !== null && val !== undefined) node.style.setProperty(name, String(val));
      }
      continue;
    }
    if (key === 'dataset' && typeof raw === 'object') {
      for (const [name, val] of Object.entries(raw)) {
        if (val !== null && val !== undefined) node.setAttribute(`data-${name}`, String(val));
      }
      continue;
    }
    if (URL_ATTRS.has(lower)) {
      const safe = safeHttpUrl(String(raw));
      if (safe) node.setAttribute(key, safe);
      continue; // anything else is dropped: the element simply stays inert
    }
    if (!ns && VALUE_TAGS.has(tag) && key === 'value') {
      node.value = String(raw);
      continue;
    }
    if (BOOLEAN_ATTRS.has(lower)) {
      node.setAttribute(key, '');
      if (!ns && (lower === 'checked' || lower === 'selected') && 'checked' in node) node[lower] = true;
      continue;
    }
    node.setAttribute(key, raw === true ? '' : String(raw));
  }
}

function appendAll(node, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false || child === true) continue;
    if (Array.isArray(child)) appendAll(node, child);
    else if (typeof child === 'string' || typeof child === 'number') node.append(globalThis.document.createTextNode(String(child)));
    else node.append(child);
  }
}

/** el('div', {class: 'x', onclick: fn}, 'text', childNode, [more]) */
export function el(tag, attrs, ...children) {
  const node = globalThis.document.createElement(tag);
  applyAttrs(node, tag, attrs, false);
  appendAll(node, children);
  if (attrs && tag === 'select' && attrs.value !== undefined && attrs.value !== null) node.value = String(attrs.value);
  if (tag === 'a' && node.getAttribute('target') === '_blank') node.setAttribute('rel', 'noopener noreferrer');
  return node;
}

export function svgEl(tag, attrs, ...children) {
  const node = globalThis.document.createElementNS(SVG_NS, tag);
  applyAttrs(node, tag, attrs, true);
  appendAll(node, children);
  return node;
}

/**
 * Text from outside (a rule name, a work package subject) that is put inside a sentence: the isolate ends any bidi override left
 * open in it, so the words after it ("will stop matching.") are not reordered. Invisible for ordinary text.
 */
export function isolate(text) {
  return `\u2068${text}\u2069`;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

/** A link that is only a link for http(s) targets; otherwise plain text. */
export function link(url, label, attrs = {}) {
  const safe = safeHttpUrl(url);
  if (!safe || safe.startsWith('#')) return el('span', attrs, label);
  return el('a', { ...attrs, href: safe, target: '_blank', rel: 'noopener noreferrer' }, label);
}

// --------------------------------------------------------------------------- icons

const ICONS = {
  check: [['path', { d: 'M5 12.5l4.5 4.5L19 7.5' }]],
  x: [['path', { d: 'M6 6l12 12M18 6L6 18' }]],
  alert: [['path', { d: 'M12 3.5l9.5 16.5h-19z' }], ['path', { d: 'M12 10v4.5M12 17.4h.01' }]],
  info: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M12 11v5.5M12 7.6h.01' }]],
  circle: [['circle', { cx: 12, cy: 12, r: 8 }]],
  copy: [['rect', { x: 8, y: 8, width: 11, height: 12, rx: 2 }], ['path', { d: 'M5 16V6a2 2 0 0 1 2-2h8' }]],
  external: [['path', { d: 'M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5' }]],
  chevron: [['path', { d: 'M6 9l6 6 6-6' }]],
  pause: [['path', { d: 'M8 5v14M16 5v14' }]],
  play: [['path', { d: 'M7 4.5v15l12-7.5z' }]],
  trash: [['path', { d: 'M4 7h16M10 11v6M14 11v6M6 7l1 12h10l1-12M9 7V4h6v3' }]],
  edit: [['path', { d: 'M4 20l4-1 11-11-3-3L5 16z' }]],
  plus: [['path', { d: 'M12 5v14M5 12h14' }]],
  refresh: [['path', { d: 'M20 11a8 8 0 1 0-2.3 5.7M20 5v6h-6' }]],
  search: [['circle', { cx: 11, cy: 11, r: 6.5 }], ['path', { d: 'M16 16l5 5' }]],
  help: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M9.5 9.5a2.5 2.5 0 1 1 3.6 2.2c-.8.4-1.1 1-1.1 1.8M12 17h.01' }]],
  sun: [['circle', { cx: 12, cy: 12, r: 4 }], ['path', { d: 'M12 2.5v2.5M12 19v2.5M2.5 12H5M19 12h2.5M5.2 5.2L7 7M17 17l1.8 1.8M5.2 18.8L7 17M17 7l1.8-1.8' }]],
};

/** Decorative inline icon (aria-hidden); the meaning is always carried by adjacent text. */
export function icon(name, { size = 16, class: cls } = {}) {
  const parts = ICONS[name] || ICONS.circle;
  return svgEl(
    'svg',
    {
      class: ['icon', cls],
      viewBox: '0 0 24 24',
      width: size,
      height: size,
      fill: 'none',
      stroke: 'currentColor',
      'stroke-width': 2,
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
      'aria-hidden': 'true',
      focusable: 'false',
    },
    parts.map(([tag, a]) => svgEl(tag, a)),
  );
}

const KIND_ICON = { ok: 'check', success: 'check', error: 'x', critical: 'x', warn: 'alert', warning: 'alert', info: 'info', todo: 'circle', optional: 'circle' };

/** Status mark: icon + visible label, never colour alone. */
export function statusMark(kind, text) {
  return el('span', { class: ['status', `status-${kind}`] }, icon(KIND_ICON[kind] || 'circle'), text ? el('span', null, text) : null);
}

export function badge(text, kind = 'neutral', attrs = {}) {
  return el('span', { ...attrs, class: ['badge', `badge-${kind}`] }, text);
}

export function loading(label = 'Loading…') {
  return el('div', { class: 'loading', role: 'status' }, el('span', { class: 'spinner', 'aria-hidden': 'true' }), el('span', null, label));
}

export function emptyState(title, text, ...actions) {
  return el('div', { class: 'empty' }, el('p', { class: 'empty-title' }, title), text ? el('p', { class: 'muted' }, text) : null, actions.length ? el('div', { class: 'row gap' }, actions) : null);
}

/** Error panel with a retry button. The message is shown through textContent and cut to 300 chars. */
export function errorPanel(err, onRetry) {
  const message = truncate(err && err.message ? err.message : String(err));
  return el(
    'div',
    { class: 'panel panel-error', role: 'alert' },
    el('p', { class: 'strong' }, statusMark('error', 'Something went wrong')),
    el('p', null, message),
    onRetry ? el('button', { type: 'button', class: 'btn', onclick: onRetry }, icon('refresh'), 'Try again') : null,
  );
}

let idCounter = 0;
export function uid(prefix = 'kiply') {
  idCounter += 1;
  return `${prefix}-${idCounter}`;
}

/** Labelled form row. `control` may be a node or an array of nodes. */
export function field(label, control, { hint, id, wide, className } = {}) {
  const fid = id || uid('f');
  const first = Array.isArray(control) ? control[0] : control;
  if (first && first.setAttribute && !first.getAttribute('id') && /^(INPUT|SELECT|TEXTAREA)$/.test(first.tagName || '')) first.setAttribute('id', fid);
  const hintId = hint ? `${fid}-hint` : null;
  if (hintId && first && first.setAttribute) first.setAttribute('aria-describedby', hintId);
  return el(
    'div',
    { class: ['field', wide && 'field-wide', className] },
    el('label', { class: 'field-label', for: (first && first.getAttribute && first.getAttribute('id')) || fid }, label),
    el('div', { class: 'field-control' }, control),
    hint ? el('p', { class: 'hint', id: hintId }, hint) : null,
  );
}

export function shortText(text, max = 300) {
  return truncate(text, max);
}

// --------------------------------------------------------------------------- dates and numbers

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const pad2 = (n) => String(n).padStart(2, '0');

export function parseDay(day) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day));
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  // Date rolls 2026-02-31 over to March: refuse such days instead of silently moving them.
  if (Number.isNaN(d.getTime()) || d.getMonth() !== Number(m[2]) - 1 || d.getDate() !== Number(m[3])) return null;
  return d;
}

export function dayString(date) {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

export function todayStr(now = new Date()) {
  return dayString(now);
}

export function addDays(day, n) {
  const d = parseDay(day);
  d.setDate(d.getDate() + n);
  return dayString(d);
}

export function mondayOf(day) {
  const d = parseDay(day);
  d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
  return dayString(d);
}

// ui.week_starts_monday (Settings > Appearance), for every view. Read from the daemon when a view first needs it and again
// after the settings are saved (forgetWeekStart), so a change applies to the Timeline and Assign without a reload.
let weekStartsMondayPref = null; // null: not read yet (Monday until then)

/** Whether weeks start on Monday (true) or Sunday. `read(path)` is the GET to use (a view's injectable one). */
export async function weekStartsMonday(read = get) {
  if (weekStartsMondayPref === null) {
    try {
      const s = await read('/api/settings');
      const cfg = (s && s.settings) || s || {};
      weekStartsMondayPref = !(cfg.ui && cfg.ui.week_starts_monday === false);
    } catch {
      return true; // not remembered: the next view asks again
    }
  }
  return weekStartsMondayPref;
}

/** The settings were saved: the next view reads the week start again. */
export function forgetWeekStart() {
  weekStartsMondayPref = null;
}

/** First day of the week containing `day`: its Monday, or with `mondayStart` false its Sunday (a Sunday starts its own week). */
export function weekStartOf(day, mondayStart = weekStartsMondayPref !== false) {
  const monday = mondayOf(day);
  if (mondayStart) return monday;
  return parseDay(day).getDay() === 0 ? day : addDays(monday, -1);
}

/** The week of `day` up to `today` at most, starting on the preferred day unless `mondayStart` says otherwise. */
export function weekRange(day, today = todayStr(), mondayStart = weekStartsMondayPref !== false) {
  const from = weekStartOf(day, mondayStart);
  const last = addDays(from, 6);
  return { from, to: last > today ? today : last };
}

/** The longest range the daemon previews or assigns over (api.MAX_RANGE_DAYS). */
export const PREVIEW_MAX_DAYS = 400;

/**
 * First day of a rule preview that includes the whole week of `scopeFrom`, kept within the daemon's range cap. POST /api/assign never
 * counts days older than the cap either, so the numbers a preview shows are the numbers the assignment reports.
 */
export function previewStartDay(scopeFrom, today = todayStr()) {
  const lo = mondayOf(scopeFrom);
  const floor = addDays(today, -(PREVIEW_MAX_DAYS - 1));
  return lo < floor ? floor : lo;
}

/**
 * The Monday of the earliest day inside `scope` ({from, to}) on which a new rule would claim time, from the `days` of POST
 * /api/rules/preview asked with no start day; null when it claims none there. A rule that remembers the ticked or suggested time starts
 * there: a later start leaves that earlier time unassigned although the selection counted it. Days outside the scope (older, or after its
 * end) are not that time and do not move the start.
 */
export function earliestClaimMonday(preview, scope) {
  const days = Object.entries((preview && preview.days) || {})
    .filter(([d, s]) => /^\d{4}-\d{2}-\d{2}$/.test(d) && d >= scope.from && d <= scope.to && Number(s) > 0)
    .map(([d]) => d)
    .sort();
  return days.length ? mondayOf(days[0]) : null;
}

/** One POST /api/assign carries at most this many clauses (rules.MAX_CLAUSES in the daemon; more is a 400 bad_clauses). */
export const MAX_CLAUSES_PER_CALL = 20;

/**
 * The calls that apply `body` (a POST /api/assign body) whatever its number of clauses: runs of at most MAX_CLAUSES_PER_CALL, in order.
 * The daemon appends the later calls to the rule the first one made (same work package, start, activity and comment). Everything but
 * the clauses is kept; the explicit time ranges go with the first call only, so they are assigned once.
 */
export function assignBodies(body) {
  const clauses = Array.isArray(body && body.clauses) ? body.clauses : [];
  if (clauses.length <= MAX_CLAUSES_PER_CALL) return [body];
  const bodies = [];
  for (let i = 0; i < clauses.length; i += MAX_CLAUSES_PER_CALL) {
    const part = { ...body, clauses: clauses.slice(i, i + MAX_CLAUSES_PER_CALL) };
    if (i > 0) delete part.ranges;
    bodies.push(part);
  }
  return bodies;
}

/**
 * Send `bodies` to POST /api/assign with `send(path, body)`, one after the other, and stop at the first failure. Never throws:
 * `responses` are the calls that were applied, `error` is why the next one was not (null when all were).
 */
export async function postAssignBodies(bodies, send) {
  const responses = [];
  try {
    for (const b of bodies) responses.push(await send('/api/assign', b));
  } catch (error) {
    return { responses, error };
  }
  return { responses, error: null };
}

/**
 * Body of POST /api/assign/undo for one POST /api/assign response, or for the responses of a chunked assign (one undo, one transaction).
 * A later call appends to the rule an earlier one made, and an undo writes the rule again, so a restore record can only match
 * once: the records of one rule are merged into one that holds the OLDEST content (before the first call touched the rule) with the
 * `expected_updated_at` of the NEWEST call (the stamp the rule has unless somebody edited it since, which the daemon still checks).
 */
export function undoBody(responses) {
  const list = Array.isArray(responses) ? responses : [responses];
  const created = [];
  const manual = [];
  const byRule = new Map();
  const bare = [];
  for (const r of list) {
    created.push(...(r?.created_rule_ids || []));
    manual.push(...(r?.created_manual_ids || []));
    const records = r?.replaced ?? r?.replaced_rule_ids ?? [];
    for (const rec of Array.isArray(records) ? records : []) {
      if (!rec || typeof rec !== 'object' || !Number.isInteger(rec.rule_id)) bare.push(rec); // the daemon ignores these
      else byRule.set(rec.rule_id, byRule.has(rec.rule_id) ? { ...byRule.get(rec.rule_id), expected_updated_at: rec.expected_updated_at } : rec);
    }
  }
  return { created_rule_ids: created, created_manual_ids: manual, replaced: [...byRule.values(), ...bare] };
}

export function isWeekend(day) {
  const d = parseDay(day);
  return !!d && (d.getDay() === 0 || d.getDay() === 6);
}

export function weekdayShort(day) {
  const d = parseDay(day);
  return d ? WEEKDAYS[d.getDay()] : '';
}

/** "Thu 3 Dec" (+ year when asked). */
export function fmtDay(day, { year = false } = {}) {
  const d = parseDay(day);
  if (!d) return String(day ?? '');
  return `${WEEKDAYS[d.getDay()]} ${d.getDate()} ${MONTHS[d.getMonth()]}${year ? ` ${d.getFullYear()}` : ''}`;
}

/** "2h 05m", "45m", "30s". */
export function fmtDuration(seconds) {
  const s = Number(seconds);
  if (!Number.isFinite(s) || s <= 0) return '0s';
  if (s < 60) return Math.round(s) === 60 ? '1m' : `${Math.round(s)}s`;
  const minutes = Math.round(s / 60);
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h ${pad2(minutes % 60)}m`;
}

/**
 * The wording shared by the block dialog and the slice details when part of a manual block lies over locked time. Locked time
 * never counts, whatever covers it (SPEC 5.4a), so the user has to be told that the block is shorter than it looks.
 */
export function lockedBlockText(seconds) {
  const part = Number(seconds) >= 1 ? fmtDuration(seconds) : 'Part';
  return `${part} of this block is locked time. Locked time never counts, so it is not part of the block.`;
}

const tsDate = (ts) => new Date(ts === null || ts === undefined || ts === '' ? NaN : Number(ts) * 1000);

/** Local wall clock "09:41". */
export function fmtClock(ts) {
  const d = tsDate(ts);
  if (Number.isNaN(d.getTime())) return '--:--';
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

export function fmtClockSeconds(ts) {
  const d = tsDate(ts);
  return Number.isNaN(d.getTime()) ? '--:--:--' : `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

export function fmtDateTime(ts) {
  const d = tsDate(ts);
  if (Number.isNaN(d.getTime())) return '';
  return `${fmtDay(dayString(d))} ${fmtClock(ts)}`;
}

/** Whole minutes as the compact "7h48", "1h20", "45m", "0m" used in sentences and day panels. */
export function fmtHours(minutes) {
  const m = Math.round(Number(minutes));
  if (!Number.isFinite(m) || m <= 0) return '0m';
  if (m < 60) return `${m}m`;
  return `${Math.floor(m / 60)}h${pad2(m % 60)}`;
}

export function fmtDecimalHours(minutes) {
  const h = Number(minutes) / 60;
  return Number.isFinite(h) ? `${(Math.round(h * 100) / 100).toString()} h` : '';
}

export function fmtAgo(seconds) {
  const s = seconds === null || seconds === undefined || seconds === '' ? NaN : Number(seconds);
  if (!Number.isFinite(s)) return 'never';
  if (s < 10) return 'just now';
  if (s < 90) return `${Math.round(s)}s ago`;
  if (s < 5400) return `${Math.round(s / 60)}m ago`;
  if (s < 172800) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

// --------------------------------------------------------------------------- clipboard

export async function copyText(text, what = 'Copied') {
  const nav = globalThis.navigator;
  try {
    if (nav && nav.clipboard && globalThis.isSecureContext !== false) {
      await nav.clipboard.writeText(text);
    } else {
      throw new Error('clipboard unavailable');
    }
  } catch {
    const ta = el('textarea', { 'aria-hidden': 'true', tabindex: '-1', style: { position: 'fixed', left: '-9999px', top: '0' } });
    ta.value = text;
    globalThis.document.body.append(ta);
    ta.select();
    let ok = false;
    try {
      ok = globalThis.document.execCommand('copy');
    } catch {
      ok = false;
    }
    ta.remove();
    if (!ok) {
      toast('Could not copy: select the text and copy it manually.', { kind: 'error' });
      return false;
    }
  }
  toast(what, { kind: 'success', timeoutMs: 2000 });
  return true;
}

export function copyButton(text, label = 'Copy', { what } = {}) {
  return el(
    'button',
    { type: 'button', class: 'btn btn-small', onclick: () => copyText(typeof text === 'function' ? text() : text, what || `${label} copied`) },
    icon('copy'),
    label,
  );
}

// --------------------------------------------------------------------------- toasts

let toastHost = null;
const MAX_TOASTS = 4;

function ensureToastHost() {
  if (toastHost && toastHost.isConnected) return toastHost;
  toastHost = el('div', { class: 'toasts', id: 'toasts', role: 'region', 'aria-label': 'Notifications' });
  globalThis.document.body.append(toastHost);
  return toastHost;
}

/** @returns {{dismiss: () => void}} */
export function toast(message, { actionLabel, onAction, kind = 'info', timeoutMs } = {}) {
  const host = ensureToastHost();
  const duration = timeoutMs ?? (actionLabel ? 10_000 : kind === 'error' ? 9000 : 4500);
  let timer = null;
  let done = false;
  const node = el('div', { class: ['toast', `toast-${kind}`], role: kind === 'error' ? 'alert' : 'status' });
  const dismiss = () => {
    if (done) return;
    done = true;
    if (timer) clearTimeout(timer);
    node.remove();
  };
  const arm = () => {
    if (timer) clearTimeout(timer);
    if (duration > 0) timer = setTimeout(dismiss, duration);
  };
  node.append(
    icon(kind === 'error' ? 'x' : kind === 'success' ? 'check' : 'info'),
    el('span', { class: 'toast-msg' }, truncate(message, 400)),
  );
  if (actionLabel) {
    node.append(
      el(
        'button',
        {
          type: 'button',
          class: 'btn btn-small toast-action',
          onclick: async () => {
            dismiss();
            if (onAction) await onAction();
          },
        },
        actionLabel,
      ),
    );
  }
  node.append(el('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Dismiss notification', onclick: dismiss }, icon('x')));
  node.addEventListener('pointerenter', () => timer && clearTimeout(timer));
  node.addEventListener('pointerleave', arm);
  node.addEventListener('focusin', () => timer && clearTimeout(timer));
  node.addEventListener('focusout', arm);
  host.append(node);
  while (host.children.length > MAX_TOASTS) host.firstChild.remove();
  arm();
  return { dismiss };
}

// --------------------------------------------------------------------------- dialogs

/**
 * Modal dialog on the native <dialog> element: focus is trapped, Esc closes, the page behind is inert and
 * focus returns to the opener. The caller owns the content; `close()` is idempotent.
 */
export function openDialog(contentNode, { title, onClose, wide = false } = {}) {
  const doc = globalThis.document;
  const opener = doc.activeElement;
  const titleId = uid('dlg-title');
  const dlg = el('dialog', { class: ['dlg', wide && 'dlg-wide'], 'aria-labelledby': titleId });
  const closeBtn = el('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Close dialog' }, icon('x'));
  dlg.append(
    el('header', { class: 'dlg-head' }, el('h2', { id: titleId, class: 'dlg-title' }, title || ''), closeBtn),
    el('div', { class: 'dlg-body' }, contentNode),
  );
  let closed = false;
  const finish = () => {
    if (closed) return;
    closed = true;
    dlg.remove();
    if (opener && typeof opener.focus === 'function' && opener.isConnected) opener.focus();
    if (onClose) onClose();
  };
  const handle = {
    element: dlg,
    close() {
      if (closed) return;
      if (typeof dlg.close === 'function' && dlg.open) dlg.close();
      finish();
    },
  };
  closeBtn.addEventListener('click', () => handle.close());
  dlg.addEventListener('close', finish);
  dlg.addEventListener('cancel', (e) => {
    e.preventDefault(); // we close ourselves so onClose always runs exactly once
    handle.close();
  });
  doc.body.append(dlg);
  if (typeof dlg.showModal === 'function') dlg.showModal();
  else dlg.setAttribute('open', '');
  return handle;
}

/** @returns {Promise<boolean>} */
export function confirmDialog({ title, body, confirmLabel = 'Confirm', cancelLabel = 'Cancel', danger = false } = {}) {
  return new Promise((resolve) => {
    let result = false;
    const confirmBtn = el('button', { type: 'button', class: ['btn', danger ? 'btn-danger' : 'btn-primary'], onclick: () => { result = true; handle.close(); } }, confirmLabel);
    const cancelBtn = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, cancelLabel);
    const content = el(
      'div',
      { class: 'stack' },
      el('div', { class: 'dlg-text' }, typeof body === 'string' ? el('p', null, body) : body),
      el('div', { class: 'dlg-actions' }, cancelBtn, confirmBtn),
    );
    const handle = openDialog(content, { title, onClose: () => resolve(result) });
    (danger ? cancelBtn : confirmBtn).focus();
  });
}

/** The assign dialog lives in its own module (large, only needed on demand). */
export async function openAssignDialog(options) {
  const mod = await import('./assign_dialog.js');
  return mod.openAssignDialog(options);
}

export async function openBlockDialog(options) {
  const mod = await import('./assign_dialog.js');
  return mod.openBlockDialog(options);
}

/** "Link this branch to a work package" (branch_link.js, loaded on demand). */
export async function openBranchLinkDialog(link, options) {
  const mod = await import('./branch_link.js');
  return mod.openBranchLinkDialog(link, options);
}

/** Branches a branch link is refused for: the default branches, never merged into themselves (rules.DEFAULT_BRANCHES). */
export const DEFAULT_BRANCHES = ['main', 'master', 'dev', 'develop'];

/**
 * `{repo_path, branch, wp_hint: null}` for facets that name a work branch of a repository (the timeline shows both on a block), else
 * null. The daemon checks the rest when the rule is created.
 */
export function branchLinkOf(facets) {
  const f = facets || {};
  const repo = f.repo_path;
  const branch = f.branch;
  if (typeof repo !== 'string' || !repo.startsWith('/') || typeof branch !== 'string' || !branch || DEFAULT_BRANCHES.includes(branch.toLowerCase())) return null;
  return { repo_path: repo, branch, wp_hint: null };
}

// --------------------------------------------------------------------------- shared state, status, navigation

const today = todayStr();
export const state = {
  day: today,
  range: weekRange(today, today),
  status: null,
  statusError: null,
};

const statusListeners = new Set();

function notifyStatus() {
  for (const fn of [...statusListeners]) {
    try {
      fn(state.status, state.statusError);
    } catch (exc) {
      // a broken listener must not stop the others
      globalThis.console?.error?.('status listener failed', exc && exc.name);
    }
  }
}

/** Subscribe to /api/status updates. Called immediately when a status is already known. Returns an unsubscribe fn. */
export function onStatus(fn) {
  statusListeners.add(fn);
  if (state.status || state.statusError) {
    try {
      fn(state.status, state.statusError);
    } catch {
      /* ignored */
    }
  }
  return () => statusListeners.delete(fn);
}

let inFlight = null;
export function refreshStatus() {
  if (inFlight) return inFlight;
  inFlight = (async () => {
    try {
      state.status = await get('/api/status');
      state.statusError = null;
    } catch (exc) {
      if (exc && exc.status === 401) {
        // the session is gone (api.js shows the pair screen): polling again would only repeat the 401 every few seconds
        // until a new pairing starts it again
        stopStatusPolling();
        return state.status;
      }
      if (exc && exc.name === 'AbortError') return state.status;
      state.statusError = exc;
    } finally {
      inFlight = null;
      notifyStatus();
    }
    return state.status;
  })();
  return inFlight;
}

let pollTimer = null;
let fastHolders = 0;
const SLOW_MS = 8000;
const FAST_MS = 3000;

function schedulePoll() {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    if (!globalThis.document?.hidden) await refreshStatus();
    if (pollTimer) schedulePoll(); // not when that refresh stopped the polling (401)
  }, fastHolders > 0 ? FAST_MS : SLOW_MS);
}

let visibilityHooked = false;

export function startStatusPolling() {
  if (pollTimer) return;
  refreshStatus();
  schedulePoll();
  if (visibilityHooked) return; // once, however often polling is stopped and started again (a new pairing)
  visibilityHooked = true;
  globalThis.document?.addEventListener('visibilitychange', () => {
    if (pollTimer && !globalThis.document.hidden) refreshStatus();
  });
}

export function stopStatusPolling() {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = null;
}

export const isStatusPolling = () => pollTimer !== null;

/** Ask for the 3 s cadence while something (the Finish-setup card) is visible. Returns a release fn. */
export function wantFastStatus() {
  fastHolders += 1;
  if (pollTimer) schedulePoll();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    fastHolders = Math.max(0, fastHolders - 1);
    if (pollTimer) schedulePoll();
  };
}

export function navigate(hash) {
  const target = hash.startsWith('#') ? hash : `#${hash}`;
  const loc = globalThis.location;
  if (loc.hash === target) {
    globalThis.window.dispatchEvent(new globalThis.Event('hashchange'));
  } else {
    loc.hash = target;
  }
}

/** Tell the current view that stored data changed (assign, undo, rules...). Views may listen to refresh. */
export function announceChange() {
  globalThis.document.dispatchEvent(new globalThis.CustomEvent('kiply:changed'));
}
