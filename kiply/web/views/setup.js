// "Finish setup" card pinned on the Timeline until the window collector and OpenProject are ready.
//
// It renders exactly what /api/status.setup says (it never invents a state) and polls every 3 s while it is
// visible, so the user can follow the instructions in another window and watch the rows turn green. The rows are
// listed in the order of value (see ORDER), not in the order the daemon sends them; a row whose instruction is carried
// out in Settings (VS Code, git roots, calendar) links to that section (#/settings/<section>). Only the required rows
// (window collector, OpenProject) keep the card on screen: the optional ones are listed while it is there. When the card has
// gone, the one optional step that changes what the Timeline shows (the VS Code window title) stays as a one-line nudge until
// it is done or the user dismisses it.

import { post, put } from '../api.js';
import { el, clear, icon, statusMark, copyButton, link, toast, wantFastStatus, onStatus, refreshStatus, openProjectUrl, shortText } from '../ui.js';

const REQUIRED = ['window_source', 'openproject'];
const TITLES = {
  daemon: 'Daemon',
  window_source: 'Window collector (GNOME extension)',
  browser_source: 'Browser collector (Chrome extension)',
  openproject: 'OpenProject connection',
  git_roots: 'Git repositories',
  vscode: 'VS Code window title',
  calendar: 'Calendar',
};
// The order of value: what the timeline needs first, what only adds detail last. The daemon sends its own order (calendar
// before vscode); the card sorts, and an id this file does not know yet keeps the daemon's order after the known ones.
const ORDER = ['daemon', 'window_source', 'browser_source', 'openproject', 'git_roots', 'vscode', 'calendar'];
// The Settings section (an id of settings.js) where a row's instruction is carried out, offered as a link on the row.
export const SETTINGS_SECTION = { vscode: 'integrations', git_roots: 'git', calendar: 'meetings' };
// Optional rows that keep a nudge on the Timeline after the card has gone: without the VS Code window title every window of an
// untitled multi-root workspace is recorded as "VS Code · (none)". The browser collector and the calendar only add detail.
const NUDGE_ROWS = ['vscode'];
export const NUDGE_DISMISS_KEY = 'kiply.setup_nudge_dismissed'; // a JSON list of row ids, nothing else
const dismissedMem = new Set(); // only used when the browser refuses storage
const OUTCOME = 'When the window collector and OpenProject are done, this card goes away and the Timeline starts showing the windows you use. Time before the collector connects is not recorded; the optional steps only add detail.';
const STATE_TEXT = { ok: 'Done', todo: 'To do', error: 'Problem', optional: 'Optional' };
const FALLBACK_HELP = {
  window_source: 'GNOME Shell only loads new extensions when a session starts: log out and back in once. This card updates by itself when the collector connects.',
  browser_source: 'Optional, adds the site and page of every Chrome tab. chrome://extensions → Developer mode → Load unpacked → the extension folder.',
  openproject: 'Create a personal API token in OpenProject (My account → Access tokens), paste it below and press Save key.',
  vscode: 'Settings → Integrations → Set up VS Code',
};

/** Commands, chrome:// pages and absolute paths inside an instruction get their own Copy button. */
export function extractCopyables(text) {
  const out = [];
  const seen = new Set();
  const re = /`([^`]+)`|(chrome:\/\/[\w./-]+)|(?<![\w.:/])((?:~)?(?:\/[\w.@+-]+){2,})/g;
  for (const m of String(text || '').matchAll(re)) {
    const value = m[1] || m[2] || m[3];
    if (value && !seen.has(value)) {
      seen.add(value);
      out.push(value);
    }
  }
  return out;
}

/** The rows of the card in the order of value (a copy; the daemon's own order is not meaningful). */
export function orderedRows(rows) {
  const rank = (r) => {
    const i = ORDER.indexOf(r.id);
    return i < 0 ? ORDER.length : i;
  };
  return (Array.isArray(rows) ? [...rows] : []).map((r, i) => ({ r, i })).sort((a, b) => rank(a.r) - rank(b.r) || a.i - b.i).map((x) => x.r);
}

export function setupState(status, err) {
  const rows = status && Array.isArray(status.setup) ? status.setup : [];
  if (!status) return { rows: [], complete: false, unknown: true, err };
  // a required row the daemon did not send is not "done": setup only completes when every required step reports ok
  const complete = REQUIRED.every((id) => rows.some((r) => r.id === id && r.state === 'ok'));
  return { rows, complete, unknown: false, err };
}

/** The row ids whose nudge the user dismissed; junk in storage is ignored. */
function dismissedIds() {
  const ids = new Set(dismissedMem);
  try {
    const raw = JSON.parse(globalThis.localStorage.getItem(NUDGE_DISMISS_KEY) || '[]');
    if (Array.isArray(raw)) raw.filter((x) => typeof x === 'string').forEach((x) => ids.add(x));
  } catch {
    /* no storage or not JSON: nothing is dismissed */
  }
  return ids;
}

function dismissNudge(id) {
  const ids = dismissedIds();
  ids.add(id);
  try {
    globalThis.localStorage.setItem(NUDGE_DISMISS_KEY, JSON.stringify([...ids].filter((x) => NUDGE_ROWS.includes(x))));
  } catch {
    dismissedMem.add(id); // storage disabled: the dismissal lasts for this page
  }
}

/** Test hook: forget every dismissal (the page-lifetime fallback and the stored list). */
export function _resetDismissals() {
  dismissedMem.clear();
  try {
    globalThis.localStorage.removeItem(NUDGE_DISMISS_KEY);
  } catch {
    /* no storage */
  }
}

/** The optional row to nudge about once the card is gone (null while the card is on screen, when nothing is left to do or after Dismiss). */
export function nudgeRow(state) {
  if (!state || state.unknown || !state.complete) return null;
  const dismissed = dismissedIds();
  return state.rows.find((r) => NUDGE_ROWS.includes(r.id) && r.state !== 'ok' && !dismissed.has(r.id)) || null;
}

let unsub = null;
let release = null;
let slot = null;
let card = null;
let nudge = null;
let nudgeKey = null;
let list = null;
let outcome = null;
let wasShown = false;
const rowNodes = new Map();

function buildOpenProjectExtras() {
  const keyInput = el('input', { type: 'password', autocomplete: 'off', spellcheck: 'false', 'aria-label': 'OpenProject API key', placeholder: 'Paste your OpenProject API key' });
  const result = el('p', { class: 'hint', role: 'status' });
  const linkSlot = el('span');
  const busy = (on) => [testBtn, saveBtn].forEach((b) => { b.disabled = on; });
  const show = (ok, text) => {
    clear(result);
    result.append(statusMark(ok ? 'ok' : 'error', shortText(text)));
  };
  async function test() {
    busy(true);
    try {
      const r = await post('/api/op/test', keyInput.value.trim() ? { api_key: keyInput.value.trim() } : {});
      if (r && r.ok) show(true, `Connected${r.user && r.user.name ? ` as ${r.user.name}` : ''}.`);
      else show(false, (r && r.message) || 'The connection test failed.');
      return !!(r && r.ok);
    } catch (exc) {
      show(false, exc.message);
      return false;
    } finally {
      busy(false);
    }
  }
  async function save() {
    const key = keyInput.value.trim();
    if (!key) {
      show(false, 'Paste the key first.');
      return;
    }
    if (!(await test())) return;
    busy(true);
    try {
      await put('/api/settings', { openproject: { api_key: key } });
      keyInput.value = '';
      toast('API key saved.', { kind: 'success' });
      await refreshStatus();
    } catch (exc) {
      show(false, exc.message);
    } finally {
      busy(false);
    }
  }
  const testBtn = el('button', { type: 'button', class: 'btn', onclick: test }, 'Test connection');
  const saveBtn = el('button', { type: 'button', class: 'btn btn-primary', onclick: save }, 'Save key');
  const form = el('form', { class: 'stack-tight', onsubmit: (e) => { e.preventDefault(); save(); } }, keyInput, el('div', { class: 'row gap' }, testBtn, saveBtn, linkSlot), result);
  return {
    node: form,
    update(status) {
      clear(linkSlot);
      const base = status && status.openproject && status.openproject.base_url;
      const safe = openProjectUrl(base, 'my/access_tokens');
      if (safe) linkSlot.append(link(safe, 'Open my access tokens', {}), ' ', icon('external'));
    },
  };
}

function renderRow(row, status) {
  let entry = rowNodes.get(row.id);
  if (!entry) {
    const head = el('div', { class: 'setup-head' });
    const body = el('div');
    const iconSlot = el('span');
    const extras = el('div', { class: 'setup-extra' });
    const li = el('li', { class: 'setup-row' }, iconSlot, el('div', null, head, body, extras));
    entry = { li, head, body, iconSlot, extras, extra: null };
    if (row.id === 'openproject') {
      entry.extra = buildOpenProjectExtras();
      extras.append(entry.extra.node);
    }
    rowNodes.set(row.id, entry);
    list.append(li);
  }
  entry.li.setAttribute('class', `setup-row setup-${row.state}`);
  clear(entry.iconSlot);
  entry.iconSlot.append(icon(row.state === 'ok' ? 'check' : row.state === 'error' ? 'x' : row.state === 'todo' ? 'alert' : 'circle', { size: 18 }));
  clear(entry.head);
  entry.head.append(el('span', { class: 'setup-title' }, TITLES[row.id] || row.id.replace(/_/g, ' ')), ' ', statusMark(row.state, STATE_TEXT[row.state] || row.state));
  clear(entry.body);
  if (row.detail) entry.body.append(el('div', { class: 'muted break' }, shortText(row.detail)));
  if (row.state !== 'ok') {
    const instruction = row.action || FALLBACK_HELP[row.id] || '';
    if (instruction) {
      const act = el('div', { class: 'setup-action' }, el('span', { class: 'break' }, shortText(instruction, 400)));
      for (const c of extractCopyables(instruction)) act.append(copyButton(c, `Copy ${c.length > 28 ? 'path' : c}`, { what: 'Copied' }));
      const section = SETTINGS_SECTION[row.id];
      if (section) act.append(el('a', { class: 'btn btn-small', href: `#/settings/${section}` }, 'Open these settings'));
      entry.body.append(act);
    }
  }
  if (entry.extras) {
    entry.extras.hidden = row.state === 'ok' || !entry.extra;
    if (entry.extra) entry.extra.update(status);
  }
}

function renderNudge(row) {
  const key = row ? `${row.id}|${row.state}|${row.detail || ''}` : null;
  if (key === nudgeKey) return; // rebuilding would drop the focus of its buttons
  nudgeKey = key;
  clear(nudge);
  nudge.hidden = !row;
  if (!row) return;
  const dismiss = el('button', { type: 'button', class: 'btn btn-small', 'aria-label': `Dismiss the ${TITLES[row.id] || row.id} suggestion`, onclick: () => {
    dismissNudge(row.id);
    renderNudge(null);
  } }, 'Dismiss');
  const text = el('div', { class: 'grow' },
    el('span', { class: 'setup-title' }, TITLES[row.id] || row.id.replace(/_/g, ' ')), ' ', statusMark(row.state, STATE_TEXT[row.state] || row.state),
    row.detail ? el('div', { class: 'muted break' }, shortText(row.detail)) : null,
    el('div', { class: 'setup-action' },
      SETTINGS_SECTION[row.id] ? el('a', { class: 'btn btn-small', href: `#/settings/${SETTINGS_SECTION[row.id]}` }, 'Open these settings') : null, dismiss));
  nudge.append(icon('circle'), text);
}

function update(status, err) {
  if (!card) return;
  const st = setupState(status, err);
  renderNudge(nudgeRow(st));
  if (st.unknown) {
    clear(list);
    rowNodes.clear();
    list.append(el('li', { class: 'setup-row setup-error' }, icon('x', { size: 18 }), el('div', null, el('span', { class: 'setup-title' }, 'Daemon'), ' ', statusMark('error', 'Not reachable'), el('div', { class: 'muted' }, err ? shortText(err.message) : 'Waiting for the first status…'))));
    outcome.hidden = true;
    card.hidden = false;
    return;
  }
  if (st.complete) {
    if (wasShown) {
      toast('Setup complete: windows are being tracked and OpenProject is connected.', { kind: 'success' });
      wasShown = false;
    }
    card.hidden = true;
    return;
  }
  card.hidden = false;
  outcome.hidden = false;
  wasShown = true;
  if (!rowNodes.size) clear(list);
  const rows = orderedRows(st.rows);
  const ids = new Set(rows.map((r) => r.id));
  for (const [id, entry] of [...rowNodes]) {
    if (!ids.has(id)) {
      entry.li.remove();
      rowNodes.delete(id);
    }
  }
  rows.forEach((row) => renderRow(row, status));
  // Re-attach only when the order is wrong: moving a node drops the focus of the API key box inside it, and the card is
  // refreshed every 3 s while the user types.
  const want = rows.map((r) => rowNodes.get(r.id).li);
  if (want.some((li, i) => list.childNodes[i] !== li)) want.forEach((li) => list.append(li));
}

export default {
  id: 'setup',
  title: 'Finish setup',
  async render(container) {
    slot = container;
    clear(slot);
    rowNodes.clear();
    list = el('ul', { class: 'setup-list' });
    outcome = el('p', { class: 'muted setup-outcome' }, OUTCOME);
    const heading = el('h2', { id: 'setup-heading' }, 'Finish setup');
    card = el('section', { class: 'card setup-card', 'aria-labelledby': 'setup-heading', hidden: true }, el('div', { class: 'card-head' }, heading, el('span', { class: 'muted small' }, 'Updates every few seconds')), outcome, list);
    nudge = el('section', { class: 'notice setup-nudge', 'aria-label': 'Optional setup step', hidden: true });
    nudgeKey = null;
    slot.append(card, nudge);
    release = wantFastStatus();
    unsub = onStatus(update);
    refreshStatus();
  },
  destroy() {
    if (unsub) unsub();
    if (release) release();
    unsub = null;
    release = null;
    rowNodes.clear();
    if (slot) clear(slot);
    slot = card = list = outcome = nudge = null;
    nudgeKey = null;
    wasShown = false;
  },
};
