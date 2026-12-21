// App shell: pairing, hash router, header (tracker chip, assign-now action, pause menu), shortcuts.
//
// Views are loaded lazily with dynamic import so that a view that fails to load (or is not shipped yet)
// shows an error panel instead of taking the whole shell down.

import { ApiError, getToken, pair, post, get } from './api.js';
import { NONCE_RE, canResume, isTypingTarget, parseHash, pausedUntilText, trackerState } from './shell_logic.js';
import {
  el, clear, icon, loading, errorPanel, copyButton, toast, openDialog, openAssignDialog,
  state, onStatus, refreshStatus, startStatusPolling, stopStatusPolling, navigate, todayStr, addDays, parseDay, weekRange,
  weekStartsMonday,
} from './ui.js';

const ROUTES = {
  timeline: { title: 'Timeline', load: () => import('./views/timeline.js') },
  assign: { title: 'Assign', load: () => import('./views/assign.js') },
  rules: { title: 'Rules', load: () => import('./views/rules.js') },
  push: { title: 'Push', load: () => import('./views/push.js') },
  settings: { title: 'Settings', load: () => import('./views/settings.js') },
};
const THEME_KEY = 'kiply.theme';
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;

const dom = {
  nav: document.getElementById('nav'),
  chip: document.getElementById('chip-slot'),
  tools: document.getElementById('tools'),
  main: document.getElementById('main'),
  setupSlot: document.getElementById('setup-slot'),
  view: document.getElementById('view'),
  routeStatus: document.getElementById('route-status'),
};

let current = null; // {id, view, container}
let routeSeq = 0;
let setupView = null;
let paired = false;
let pairNotice = ''; // why the pair screen is up; survives the router re-running it without a reason
let pairScreen = null; // the pair screen while it is shown: {section, notice (the slot of its notice), message}

// --------------------------------------------------------------------------- theme

function storedTheme() {
  try {
    return globalThis.localStorage.getItem(THEME_KEY) || '';
  } catch {
    return '';
  }
}

export function applyTheme(mode) {
  const root = document.documentElement;
  if (mode === 'light' || mode === 'dark') root.setAttribute('data-theme', mode);
  else root.removeAttribute('data-theme');
  try {
    if (mode) globalThis.localStorage.setItem(THEME_KEY, mode);
    else globalThis.localStorage.removeItem(THEME_KEY);
  } catch {
    /* theme just will not persist */
  }
  document.dispatchEvent(new CustomEvent('kiply:theme', { detail: { mode } }));
}

function cycleTheme() {
  const order = ['', 'light', 'dark'];
  const now = storedTheme();
  const next = order[(order.indexOf(now) + 1) % order.length];
  applyTheme(next);
  themeBtn.setAttribute('aria-label', `Theme: ${next || 'automatic'}. Click to change.`);
  themeBtn.setAttribute('title', `Theme: ${next || 'automatic'}`);
}

// --------------------------------------------------------------------------- header

const navLinks = new Map();
let timelineBadge = null;
let assignBadge = null;
let pushBadge = null;

function buildNav() {
  clear(dom.nav);
  for (const [id, route] of Object.entries(ROUTES)) {
    const a = el('a', { href: `#/${id}`, 'data-route': id }, route.title);
    if (id === 'timeline') {
      timelineBadge = el('span', { class: 'nav-badge', hidden: true });
      a.append(timelineBadge);
    }
    if (id === 'assign') {
      assignBadge = el('span', { class: 'nav-badge', hidden: true });
      a.append(assignBadge);
    }
    if (id === 'push') {
      pushBadge = el('span', { class: 'nav-badge', hidden: true });
      a.append(pushBadge);
    }
    navLinks.set(id, a);
    dom.nav.append(a);
  }
}

function markNav(id) {
  for (const [rid, a] of navLinks) {
    if (rid === id) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
}

const REQUIRED_SETUP = ['window_source', 'openproject'];

function pendingSetup(status) {
  return (status?.setup || []).filter((r) => REQUIRED_SETUP.includes(r.id) && (r.state === 'todo' || r.state === 'error')).length;
}

function claudeBadge(badgeEl, id, title, waiting) {
  if (!badgeEl) return;
  badgeEl.hidden = waiting === 0;
  badgeEl.textContent = String(waiting);
  const link = navLinks.get(id);
  if (waiting) link.setAttribute('aria-label', `${title}, ${waiting} proposal${waiting === 1 ? '' : 's'} from Claude to review`);
  else link.removeAttribute('aria-label');
}

function updateBadge(status) {
  const n = pendingSetup(status);
  if (!timelineBadge) return;
  timelineBadge.hidden = n === 0;
  timelineBadge.textContent = String(n);
  const link = navLinks.get('timeline');
  if (n) link.setAttribute('aria-label', `Timeline, ${n} setup step${n === 1 ? '' : 's'} to finish`);
  else link.removeAttribute('aria-label');
  // Claude's proposals that wait for a decision (Settings, Claude): the assignments on the Assign tab, a push on the Push tab
  claudeBadge(assignBadge, 'assign', 'Assign', Number(status?.claude?.pending_assign) || 0);
  claudeBadge(pushBadge, 'push', 'Push', Number(status?.claude?.pending_push) || 0);
}

const STATE_LABEL = { tracking: 'Tracking', paused: 'Paused', idle: 'Idle', locked: 'Locked', offline: 'Offline', connecting: 'Connecting…' };

async function assignCurrent() {
  const status = state.status;
  const cur = status?.tracker?.current;
  if (!cur || !cur.clause) return;
  const today = todayStr();
  const seconds = cur.since ? Math.max(0, (status.now ?? Date.now() / 1000) - cur.since) : 0;
  const res = await openAssignDialog({ clauses: [cur.clause], label: cur.label, seconds, scope: { from: today, to: today } });
  if (res && res.changed) refreshStatus();
}

function renderChip(status, err) {
  const st = trackerState(status, err);
  const t = status?.tracker || {};
  const cur = t.current;
  clear(dom.chip);
  dom.chip.hidden = false;
  let label = STATE_LABEL[st];
  if (st === 'paused' && status.paused_until) label = pausedUntilText(status.paused_until, status.now, status.pause_reason);
  if (st === 'offline' && err) label = 'Daemon unreachable';
  dom.chip.append(el('span', { class: ['dot', `dot-${st}`], 'aria-hidden': 'true' }), el('span', { class: 'chip-state' }, label));
  if (st === 'offline' && !err && status) dom.chip.append(el('span', { class: 'chip-context' }, 'window collector not connected'));
  if (st === 'tracking' && cur) {
    const a = cur.assignment;
    const ctx = el('span', { class: 'chip-context', title: cur.label }, el('strong', null, cur.label));
    if (a && a.action === 'ignore') ctx.append(' → ignored');
    else if (a && (a.wp_label || a.wp_id)) ctx.append(` → ${a.wp_label || `#${a.wp_id}`}`);
    dom.chip.append(ctx);
    if (!a && cur.clause) {
      dom.chip.append(
        el('button', { type: 'button', class: 'btn btn-amber btn-small', onclick: assignCurrent, 'aria-label': `Unassigned: assign ${cur.label}` }, icon('alert'), 'Unassigned'),
      );
    }
  }
  if (t.meeting) dom.chip.append(el('span', { class: 'badge badge-info', title: t.meeting.title || 'Meeting' }, 'In meeting'));
}

// Pause menu ---------------------------------------------------------------

let pauseWrap = null;
let pauseBtn = null;
let pauseMenu = null;
let themeBtn = null;

function closePauseMenu(focusBack = false) {
  if (!pauseMenu) return;
  pauseMenu.remove();
  pauseMenu = null;
  pauseBtn.setAttribute('aria-expanded', 'false');
  if (focusBack) pauseBtn.focus();
}

async function doPause(body, okMessage) {
  closePauseMenu(true);
  try {
    const r = await post('/api/pause', body);
    await refreshStatus();
    toast(r && r.paused_until ? `${pausedUntilText(r.paused_until, undefined, r.pause_reason)}. No time is recorded meanwhile.` : okMessage, { kind: 'success' });
  } catch (exc) {
    toast(exc.message, { kind: 'error' });
  }
}

function openPauseMenu() {
  if (pauseMenu) return closePauseMenu(true);
  const paused = !state.statusError && canResume(state.status);
  const items = [
    el('button', { type: 'button', role: 'menuitem', onclick: () => doPause({ minutes: 30 }, 'Paused for 30 minutes') }, icon('pause'), 'Pause for 30 minutes'),
    el('button', { type: 'button', role: 'menuitem', onclick: () => doPause({ until: 'tomorrow' }, 'Paused until tomorrow') }, icon('pause'), 'Pause until tomorrow'),
    el('hr', { role: 'separator' }),
    el('button', { type: 'button', role: 'menuitem', disabled: !paused, onclick: () => doPause({ resume: true }, 'Tracking resumed') }, icon('play'), 'Resume tracking'),
  ];
  pauseMenu = el('div', { class: 'menu', role: 'menu', 'aria-label': 'Pause tracking' }, items);
  pauseMenu.addEventListener('keydown', (e) => {
    const btns = [...pauseMenu.querySelectorAll('button:not(:disabled)')];
    const i = btns.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); btns[(i + 1) % btns.length]?.focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); btns[(i - 1 + btns.length) % btns.length]?.focus(); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePauseMenu(true); }
    else if (e.key === 'Tab') closePauseMenu(false);
  });
  pauseWrap.append(pauseMenu);
  pauseBtn.setAttribute('aria-expanded', 'true');
  pauseMenu.querySelector('button:not(:disabled)')?.focus();
}

function buildTools() {
  clear(dom.tools);
  pauseBtn = el('button', { type: 'button', class: 'btn', 'aria-haspopup': 'menu', 'aria-expanded': 'false', onclick: openPauseMenu }, icon('pause'), 'Pause', icon('chevron'));
  pauseWrap = el('div', { class: 'menu-wrap' }, pauseBtn);
  themeBtn = el('button', { type: 'button', class: 'icon-btn', onclick: cycleTheme, 'aria-label': `Theme: ${storedTheme() || 'automatic'}. Click to change.`, title: 'Theme' }, icon('sun'));
  const helpBtn = el('button', { type: 'button', class: 'icon-btn', onclick: openHelp, 'aria-label': 'Keyboard shortcuts', title: 'Keyboard shortcuts (?)' }, icon('help'));
  dom.tools.append(pauseWrap, themeBtn, helpBtn);
  document.addEventListener('click', (e) => {
    if (pauseMenu && !pauseWrap.contains(e.target)) closePauseMenu(false);
  });
}

// --------------------------------------------------------------------------- help overlay

const SHORTCUTS = [
  [['←', '→'], 'Previous / next day (Timeline)'],
  [['t'], 'Jump to today'],
  [['a'], 'Assign the current selection'],
  [['g', 'then', 'p'], 'Go to Push'],
  [['g', 'then', 't'], 'Go to Timeline (also g a, g r, g s for Assign, Rules, Settings)'],
  [['?'], 'Show this help'],
  [['Esc'], 'Close a dialog or menu'],
];

function openHelp() {
  const rows = SHORTCUTS.map(([keys, text]) =>
    el('tr', null, el('td', { class: 'nowrap' }, keys.map((k) => (k === 'then' ? el('span', { class: 'muted' }, ' then ') : el('kbd', null, k)))), el('td', null, text)),
  );
  openDialog(
    el('div', { class: 'stack' }, el('table', { class: 'table' }, el('tbody', null, rows)), el('p', { class: 'muted small' }, 'Shortcuts are ignored while you type in a field.')),
    { title: 'Keyboard shortcuts' },
  );
}

// --------------------------------------------------------------------------- pairing

function showPair(message) {
  // An expired session sets location.hash, and the resulting route() asks for this screen again with no reason: keep the last one.
  if (message) pairNotice = message;
  message = message || pairNotice;
  paired = false;
  stopStatusPolling(); // every poll would answer 401 again; a new pairing starts it
  if (pairScreen && pairScreen.section.parentNode === dom.view) {
    // Already shown: never rebuild it or move the focus again (a screen reader would start over every time); only a
    // new reason replaces the notice.
    if (message && pairScreen.message !== message) {
      pairScreen.message = message;
      clear(pairScreen.notice);
      pairScreen.notice.append(pairNoticeEl(message));
    }
    return;
  }
  document.body.classList.add('unpaired');
  destroyCurrent();
  unmountSetup();
  dom.chip.hidden = true;
  markNav(null);
  document.title = 'Kiply · Pair this browser';
  clear(dom.view);
  const notice = el('div', null, pairNoticeEl(message));
  const section = el(
    'section',
    { class: 'card pair-screen' },
    el('h1', { tabindex: '-1' }, 'Pair this browser with Kiply'),
    notice,
    el('p', null, 'Kiply only answers a browser that was opened from your terminal. Run this command on the machine where the daemon runs:'),
    el('div', { class: 'pair-cmd' }, el('code', null, 'kiply open'), copyButton('kiply open', 'Copy', { what: 'Command copied' })),
    el('p', { class: 'muted' }, 'It opens this page with a one-time link that is valid for 60 seconds. Nothing is sent outside this computer.'),
    el('button', { type: 'button', class: 'btn', onclick: () => location.reload() }, icon('refresh'), 'Check again'),
  );
  pairScreen = { section, notice, message };
  dom.view.append(section);
  announceRoute('');
  section.querySelector('h1')?.focus();
}

/** The notice that says why the pair screen is shown (none when there is no reason). */
function pairNoticeEl(message) {
  return message ? el('p', { class: 'notice notice-warn', role: 'alert' }, icon('alert'), message) : null;
}

/**
 * Say which view is shown now, in the small live region next to the views (#route-status): only its title. The views
 * themselves are not a live region, or a screen reader would read a whole view again on every route change and refresh.
 */
function announceRoute(title) {
  const live = dom.routeStatus;
  if (!live) return;
  live.textContent = ''; // a title equal to the last one is still a change
  if (title) setTimeout(() => { live.textContent = title; }, 50);
}

async function takeNonceAndPair() {
  const m = NONCE_RE.exec(location.hash);
  if (!m) return null;
  // The one-time nonce must not stay in the address bar, history or a bookmark.
  history.replaceState(null, '', location.pathname + location.search);
  try {
    await pair(m[1]);
    pairNotice = '';
    history.replaceState(null, '', `${location.pathname}${location.search}#/timeline`);
    return true;
  } catch (exc) {
    const expired = exc instanceof ApiError && (exc.status === 401 || exc.status === 403 || exc.status === 400);
    showPair(expired ? 'That link was already used or has expired. Run kiply open again.' : exc.message);
    return false;
  }
}

// --------------------------------------------------------------------------- routing

function destroyCurrent() {
  if (!current) return;
  try {
    if (current.view && typeof current.view.destroy === 'function') current.view.destroy();
  } catch (exc) {
    globalThis.console?.error?.('view destroy failed', exc && exc.name);
  }
  current = null;
}

async function mountSetup() {
  if (setupView) return;
  try {
    const mod = await import('./views/setup.js');
    setupView = mod.default;
    await setupView.render(dom.setupSlot, {});
  } catch (exc) {
    setupView = null;
    globalThis.console?.error?.('setup card failed', exc && exc.name);
  }
}

function unmountSetup() {
  if (!setupView) return;
  try {
    setupView.destroy();
  } catch {
    /* ignored */
  }
  setupView = null;
  clear(dom.setupSlot);
}

function applyRouteState(id, params) {
  if (params.date && DAY_RE.test(params.date) && parseDay(params.date)) state.day = params.date;
  const today = todayStr();
  if (params.from && params.to && DAY_RE.test(params.from) && DAY_RE.test(params.to) && params.from <= params.to) state.range = { from: params.from, to: params.to };
  else state.range = weekRange(state.day, today);
}

async function route() {
  if (!getToken()) return showPair('');
  const { id, params } = parseHash(location.hash);
  if (id === 'pair') {
    return showPair('');
  }
  const def = ROUTES[id];
  if (!def) {
    history.replaceState(null, '', `${location.pathname}${location.search}#/timeline`);
    return route();
  }
  paired = true;
  document.body.classList.remove('unpaired');
  const seq = ++routeSeq;
  const sameView = current && current.id === id;
  await weekStartsMonday(); // the default range is the week of the day, which starts as the settings say (read once)
  if (seq !== routeSeq) return;
  destroyCurrent();
  applyRouteState(id, params);
  markNav(id);
  document.title = `Kiply · ${def.title}`;
  if (id === 'timeline') mountSetup();
  else unmountSetup();
  clear(dom.view);
  const container = el('div', { class: 'view', 'data-view': id }, loading());
  dom.view.append(container);
  let mod;
  try {
    mod = await def.load();
  } catch (exc) {
    if (seq !== routeSeq) return;
    clear(container);
    const missing = exc && /Failed to fetch|Cannot find|error loading|Unexpected token/i.test(String(exc.message));
    container.append(
      errorPanel(new Error(missing ? `The ${def.title} view could not be loaded (${def.title.toLowerCase()} module missing or invalid).` : exc.message), () => route()),
    );
    return;
  }
  if (seq !== routeSeq) return;
  const view = mod.default;
  current = { id, view, container };
  clear(container);
  try {
    await view.render(container, params);
  } catch (exc) {
    if (seq !== routeSeq) return;
    if (exc instanceof ApiError && exc.status === 401) return; // api.js already sent the user to pairing
    clear(container);
    container.append(errorPanel(exc, () => route()));
  }
  if (seq === routeSeq && !sameView) {
    announceRoute(def.title);
    const h1 = container.querySelector('h1');
    if (h1) {
      h1.setAttribute('tabindex', '-1');
      h1.focus({ preventScroll: true });
    } else {
      dom.main.focus({ preventScroll: true });
    }
  }
}

// --------------------------------------------------------------------------- keyboard

let chordAt = 0;
const CHORD_MS = 1500;
const GO = { p: 'push', t: 'timeline', a: 'assign', r: 'rules', s: 'settings' };

function dayNavAllowed() {
  return current && (current.id === 'timeline' || (current.view && current.view.dayNav === true));
}

function goDay(day) {
  const today = todayStr();
  const target = day > today ? today : day;
  navigate(`#/${current && dayNavAllowed() ? current.id : 'timeline'}?date=${target}`);
}

function onKeydown(e) {
  if (!paired || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
  if (document.querySelector('dialog[open]')) return;
  if (e.key === 'Escape') {
    closePauseMenu(true);
    return;
  }
  if (isTypingTarget(e.target)) return;
  const key = e.key;
  if (chordAt && Date.now() - chordAt < CHORD_MS) {
    chordAt = 0;
    const dest = GO[key.toLowerCase()];
    if (dest) {
      e.preventDefault();
      navigate(`#/${dest}`);
      return;
    }
  }
  if (key === 'g') {
    chordAt = Date.now();
    return;
  }
  if (key === 'ArrowLeft' || key === 'ArrowRight') {
    if (!dayNavAllowed()) return;
    e.preventDefault();
    goDay(addDays(state.day, key === 'ArrowLeft' ? -1 : 1));
  } else if (key === 't') {
    e.preventDefault();
    goDay(todayStr());
  } else if (key === 'a') {
    e.preventDefault();
    const fn = current && current.view && current.view.assignSelection;
    if (typeof fn === 'function') fn.call(current.view);
    else toast('Select some time first (drag on the Timeline or tick rows in Assign), then press a.', { kind: 'info' });
  } else if (key === '?') {
    e.preventDefault();
    openHelp();
  }
}

// --------------------------------------------------------------------------- boot

async function syncThemeFromSettings() {
  if (storedTheme()) return;
  try {
    const s = await get('/api/settings');
    const mode = (s.settings || s)?.ui?.theme;
    if (mode === 'light' || mode === 'dark') applyTheme(mode);
  } catch {
    /* theme stays automatic */
  }
}

async function onHashChange() {
  if (NONCE_RE.test(location.hash)) {
    // `kiply open` may reuse a tab that is already open on this page: pair on hash changes too.
    if ((await takeNonceAndPair()) === false) return;
    paired = true;
    document.body.classList.remove('unpaired');
    startStatusPolling();
  }
  route();
}

async function boot() {
  applyTheme(storedTheme());
  buildNav();
  buildTools();
  window.addEventListener('hashchange', onHashChange);
  window.addEventListener('kiply:unauthorized', () => showPair('Your session ended. The daemon may have restarted or rotated its tokens. Run kiply open again.'));
  document.addEventListener('keydown', onKeydown);
  document.addEventListener('kiply:set-theme', (e) => applyTheme(e.detail && e.detail.mode === 'auto' ? '' : (e.detail && e.detail.mode) || ''));
  onStatus((status, err) => {
    if (!paired) return;
    renderChip(status, err);
    updateBadge(status);
  });
  const result = await takeNonceAndPair();
  if (result === false) return;
  if (!getToken()) return showPair('');
  paired = true;
  document.body.classList.remove('unpaired');
  startStatusPolling();
  syncThemeFromSettings();
  await route();
}

boot();
