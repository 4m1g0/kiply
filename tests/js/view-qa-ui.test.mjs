// Defects found while driving the real UI in a browser: the pause chip text, the day on the "browser sites" list, and a
// view that refreshes on a timer (Timeline on today, Open windows) dropping keyboard focus and the user's table choice.
// Run: node --test tests/js/view-qa-ui.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const S = await import('../../kiply/web/shell_logic.js');
const C = await import('../../kiply/web/charts.js');
const O = await import('../../kiply/web/views/open_windows.js');
const T = await import('../../kiply/web/views/timeline.js');
const UI = await import('../../kiply/web/ui.js');

const settle = (ms = 30) => new Promise((r) => setTimeout(r, ms));
const doc = () => globalThis.document;
const byClass = (root, cls) => findAll(root, (n) => (n.attrs.get('class') || '').split(/\s+/).includes(cls));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.includes(text));
const section = (root, label) => findAll(root, (n) => n.tagName === 'SECTION' && n.getAttribute('aria-label') === label)[0];
const local = (y, m, d, hh, mm) => new Date(y, m - 1, d, hh, mm).getTime() / 1000;

// ------------------------------------------------------------------------------------------ pause chip text

test('pausedUntilText names the day when the pause ends on another day ("until 00:00" reads as already over)', () => {
  const now = local(2026, 12, 4, 10, 0);
  assert.equal(S.pausedUntilText(local(2026, 12, 4, 10, 30), now), 'Paused until 10:30');
  assert.equal(S.pausedUntilText(local(2026, 12, 4, 23, 59), now), 'Paused until 23:59');
  assert.equal(S.pausedUntilText(local(2026, 12, 5, 0, 0), now), 'Paused until tomorrow 00:00', 'what "Pause until tomorrow" produces');
  assert.equal(S.pausedUntilText(local(2026, 12, 6, 0, 0), now), 'Paused until Sun 6 Dec 00:00');
  assert.equal(S.pausedUntilText(local(2027, 1, 1, 8, 5), local(2026, 12, 31, 23, 0)), 'Paused until tomorrow 08:05', 'across a year boundary');
  assert.equal(S.pausedUntilText('nope', now), 'Paused');
  assert.match(S.pausedUntilText(local(2026, 12, 4, 10, 30)), /^Paused until /, 'now defaults to the clock');
});

// ------------------------------------------------------------------------------------------ keepFocus

function tree() {
  const root = doc().createElement('div');
  const fill = (labels) => {
    for (const c of [...root.childNodes]) root.removeChild(c);
    for (const l of labels) {
      const b = doc().createElement('button');
      b.setAttribute('aria-label', l);
      b.textContent = l;
      root.appendChild(b);
    }
  };
  doc().body.appendChild(root);
  return { root, fill };
}

test('keepFocus puts the focus back on the same control after its section was rebuilt', () => {
  resetBody();
  const { root, fill } = tree();
  fill(['one', 'two', 'three']);
  root.childNodes[1].focus();
  C.keepFocus([root], () => fill(['one', 'two', 'three']));
  assert.ok(root.contains(doc().activeElement), 'the focused node is a live one');
  assert.equal(doc().activeElement.getAttribute('aria-label'), 'two');
  // an item was added before it: the label still finds it
  C.keepFocus([root], () => fill(['zero', 'one', 'two', 'three']));
  assert.equal(doc().activeElement.getAttribute('aria-label'), 'two');
  // its label changed (a duration that ticked): the position is used
  C.keepFocus([root], () => fill(['zero', 'one', 'two (2m)', 'three']));
  assert.equal(doc().activeElement.getAttribute('aria-label'), 'two (2m)');
  // it vanished and the list got shorter: the nearest control takes the focus
  C.keepFocus([root], () => fill(['zero']));
  assert.equal(doc().activeElement.getAttribute('aria-label'), 'zero');
});

test('keepFocus leaves everything alone when the focus is elsewhere or the node survived', () => {
  resetBody();
  const { root, fill } = tree();
  const other = doc().createElement('button');
  doc().body.appendChild(other);
  fill(['a', 'b']);
  other.focus();
  C.keepFocus([root], () => fill(['a', 'b']));
  assert.equal(doc().activeElement, other, 'focus outside the rebuilt roots is not stolen');
  const keep = root.childNodes[0];
  keep.focus();
  C.keepFocus([root], () => {});
  assert.equal(doc().activeElement, keep);
  doc().body.removeChild(other);
});

test('keepFocus focuses a node again that a rebuild took out of the page and put back (taking it out blurs it)', () => {
  resetBody();
  const { root, fill } = tree();
  fill(['a', 'b', 'c']);
  const keep = root.childNodes[1];
  keep.focus();
  C.keepFocus([root], () => {
    root.removeChild(keep);
    doc().activeElement = doc().body; // what a browser does to a focused node that leaves the page
    root.insertBefore(keep, root.childNodes[1] || null);
  });
  assert.equal(doc().activeElement, keep, 'the very same node has the focus again');
});

// ------------------------------------------------------------------------------------------ Open windows

const groupsResp = (count = 3) => ({
  ts: 1764754000,
  groups: [{ app: 'chrome', label: 'Chrome', items: [
    { id: 'w1', kind: 'tab', label: 'github.com', clause: { app: 'chrome', domain: 'github.com' }, count },
    { id: 'w2', kind: 'tab', label: 'youtube.com', clause: { app: 'chrome', domain: 'youtube.com' } },
  ] }],
});

async function mountPanel(resp) {
  resetBody();
  UI.state.day = '2026-12-03';
  const state = { resp };
  installFetch({ 'GET /api/open': () => state.resp });
  const host = doc().createElement('div');
  doc().body.appendChild(host);
  const panel = O.mountOpenWindows(host, {});
  await panel.refresh();
  return { panel, host, state };
}

test('Open windows: a refresh with the same windows leaves the list, the ticks and the focus untouched', async () => {
  const { panel, host } = await mountPanel(groupsResp());
  try {
    const list = host.querySelector('.ow-groups');
    const first = list.childNodes[0];
    const box = host.querySelector('input');
    box.focus();
    await panel.refresh();
    assert.equal(list.childNodes[0], first, 'no needless rebuild (a live region would read the whole list again)');
    assert.equal(doc().activeElement, box);
    assert.match(host.textContent, /open now \(\d\d:\d\d:\d\d\)/, 'the timestamp still moves');
  } finally {
    panel.destroy();
  }
});

test('Open windows: a refresh that changes a row keeps the keyboard on the control it was on', async () => {
  const { panel, host, state } = await mountPanel(groupsResp(3));
  try {
    const boxes = () => findAll(host, (n) => n.tagName === 'INPUT');
    boxes()[1].focus();
    const oldNode = boxes()[1];
    state.resp = groupsResp(5); // github.com now has 5 tabs: the list is rebuilt
    await panel.refresh();
    assert.notEqual(boxes()[1], oldNode, 'the list really was rebuilt');
    assert.equal(doc().activeElement, boxes()[1], 'focus follows to the new node of the same row');
    assert.ok(host.contains(doc().activeElement));
  } finally {
    panel.destroy();
  }
});

test('Open windows: the browser-sites list says which day it is about', async () => {
  const { panel, host } = await mountPanel(groupsResp());
  try {
    const tabs = [{ domains: [{ domain: 'a.com', count: 1 }] }];
    panel.setDayTabs(tabs, '2026-11-30');
    assert.match(host.querySelector('details').textContent, /Browser sites seen on Mon 30 Nov \(1\)/);
    panel.setDayTabs(tabs, UI.todayStr());
    assert.match(host.querySelector('details').textContent, /Browser sites seen today \(1\)/);
    panel.setDayTabs(tabs);
    assert.match(host.querySelector('details').textContent, /Browser sites seen today \(1\)/);
  } finally {
    panel.destroy();
  }
});

// ------------------------------------------------------------------------------------------ Timeline polling

function todayPayload() {
  const today = UI.todayStr();
  const [y, m, d] = today.split('-').map(Number);
  const at = (hh, mm) => local(y, m, d, hh, mm);
  const slice = { start: at(9, 0), end: at(10, 0), seconds: 3600, track: 'foreground', kind: 'active', app: 'vscode', label: 'VS Code · atlas', ctx_key: 'vscode|project=atlas', title: null, facets: { app: 'vscode', project: 'atlas' }, assignment: null, pushed: false, billable: true };
  return {
    date: today, timezone: 'Europe/Madrid', first_ts: at(9, 0), last_ts: at(10, 0), dismissed: false, slices: [slice], meetings: [], open_windows: [], open_tabs: [{ instance: 'i', window_id: 1, type: 'normal', domains: [{ domain: 'github.com', count: 2, audible: false, focused_s: 60, titles: [] }] }],
    evidence: [], quality: { gaps: [], chrome_without_site_s: 0 },
    totals: { tracked_s: 3600, active_s: 3600, billable_s: 3600, assigned_s: 0, unassigned_s: 3600, ignored_s: 0, idle_s: 0, locked_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 0 },
    by_wp: [], by_app: [{ app: 'vscode', label: 'VS Code', seconds: 3600 }],
  };
}

async function mountToday() {
  resetBody();
  UI.state.day = UI.todayStr();
  UI.state.status = {};
  const realSet = globalThis.setInterval;
  const realClear = globalThis.clearInterval;
  const timers = new Map();
  let id = 0;
  globalThis.setInterval = (fn, ms) => { id += 1; timers.set(id, { fn, ms }); return id; };
  globalThis.clearInterval = (i) => timers.delete(i);
  const today = UI.todayStr();
  installFetch({
    'GET /api/day': () => todayPayload(),
    'GET /api/days': () => ({ days: [{ date: today, tracked_s: 3600, assigned_s: 0, unassigned_s: 3600, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 0, is_weekend: false, dismissed: false }] }),
    'GET /api/settings': () => ({ ui: { week_starts_monday: true } }),
    'GET /api/suggestions': () => ({ suggestions: [] }),
    'GET /api/activities': () => ({ groups: [] }),
    'GET /api/open': () => groupsResp(),
  });
  T._resetWeekPref();
  const container = doc().createElement('div');
  doc().body.appendChild(container);
  await T.default.render(container, {});
  const poll = [...timers.values()].find((t) => t.ms === 15000);
  const restore = () => { globalThis.setInterval = realSet; globalThis.clearInterval = realClear; };
  return { container, poll, restore };
}

test('Timeline on today: the 15 s refresh keeps the keyboard focus and the table view of a bar card', async () => {
  const { container, poll, restore } = await mountToday();
  try {
    assert.ok(poll, 'today polls');
    // keyboard focus on a day of the week strip
    const days = byClass(container, 'tl-day');
    assert.equal(days.length, 7);
    const todayIdx = days.findIndex((d) => d.getAttribute('aria-current') === 'date');
    days[todayIdx].focus();
    // the user switched "By app" to its table
    const appCard = section(container, 'By app');
    assert.equal(appCard.querySelector('.ch-pane-table').hidden, true);
    buttons(appCard, 'Table view')[0].click();
    assert.equal(appCard.querySelector('.ch-pane-table').hidden, false);

    poll.fn();
    await settle(60);

    const nowFocus = doc().activeElement;
    assert.ok(container.contains(nowFocus), 'focus did not fall onto a node that left the page');
    assert.ok(byClass(container, 'tl-day').includes(nowFocus), 'focus is still on a day of the week strip');
    assert.equal(nowFocus.getAttribute('aria-current'), 'date');
    const appCard2 = section(container, 'By app');
    assert.notEqual(appCard2, appCard, 'the card really was rebuilt');
    assert.equal(appCard2.querySelector('.ch-pane-table').hidden, false, 'the table view choice survived the refresh');
    assert.equal(appCard2.querySelector('.ch-pane-chart').hidden, true);
    assert.equal(buttons(appCard2, 'Chart view').length, 1);
    assert.equal(section(container, 'By work package').querySelector('.ch-pane-table').hidden, true, 'the other card stays on its chart');

    // switching back is remembered too
    buttons(appCard2, 'Chart view')[0].click();
    poll.fn();
    await settle(60);
    assert.equal(section(container, 'By app').querySelector('.ch-pane-table').hidden, true);
  } finally {
    T.default.destroy();
    restore();
  }
});

test('Timeline on today: focus on the Selection actions survives the refresh', async () => {
  const { container, poll, restore } = await mountToday();
  try {
    const d = todayPayload();
    // select the whole run through the table twin's Select button (the keyboard path)
    const select = buttons(container, 'Select')[0];
    select.click();
    const assign = buttons(section(container, 'Selection'), 'Assign to work package')[0];
    assign.focus();
    poll.fn();
    await settle(60);
    const f = doc().activeElement;
    assert.ok(container.contains(f), 'focus is on a live node');
    assert.match(f.textContent, /Assign to work package/);
    assert.ok(d.slices.length === 1);
  } finally {
    T.default.destroy();
    restore();
  }
});

test('Timeline: the browser-sites list of a past day says so', async () => {
  resetBody();
  const past = '2026-11-30';
  UI.state.day = past;
  UI.state.status = {};
  const base = todayPayload();
  installFetch({
    'GET /api/day': () => ({ ...base, date: past }),
    'GET /api/days': () => ({ days: [] }),
    'GET /api/settings': () => ({ ui: { week_starts_monday: true } }),
    'GET /api/suggestions': () => ({ suggestions: [] }),
    'GET /api/activities': () => ({ groups: [] }),
    'GET /api/open': () => groupsResp(),
  });
  T._resetWeekPref();
  const container = doc().createElement('div');
  doc().body.appendChild(container);
  await T.default.render(container, {});
  try {
    assert.ok(container.textContent.includes('Browser sites seen on Mon 30 Nov (1)'));
    assert.ok(!container.textContent.includes('Browser sites seen today'));
  } finally {
    T.default.destroy();
  }
});

test('Timeline: an empty day does not claim that all work is assigned', async () => {
  resetBody();
  const past = '2026-11-29';
  UI.state.day = past;
  UI.state.status = {};
  const empty = { ...todayPayload(), date: past, slices: [], first_ts: null, last_ts: null, open_tabs: [], by_app: [], totals: { tracked_s: 0, active_s: 0, billable_s: 0, assigned_s: 0, unassigned_s: 0, ignored_s: 0, idle_s: 0, locked_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 0 } };
  const tilesText = async (payload) => {
    resetBody();
    installFetch({
      'GET /api/day': () => payload,
      'GET /api/days': () => ({ days: [] }),
      'GET /api/settings': () => ({ ui: { week_starts_monday: true } }),
      'GET /api/suggestions': () => ({ suggestions: [] }),
      'GET /api/activities': () => ({ groups: [] }),
      'GET /api/open': () => groupsResp(),
    });
    T._resetWeekPref();
    const container = doc().createElement('div');
    doc().body.appendChild(container);
    await T.default.render(container, {});
    const text = byClass(container, 'tile').map((n) => n.textContent).join(' | ');
    T.default.destroy();
    return text;
  };
  const none = await tilesText(empty);
  assert.ok(none.includes('no work to assign'), none);
  assert.ok(!none.includes('all work is assigned'), none);
  const done = await tilesText({ ...todayPayload(), date: past, totals: { ...todayPayload().totals, assigned_s: 3600, unassigned_s: 0 } });
  assert.ok(done.includes('all work is assigned'), 'a worked day with nothing left keeps the reassuring text');
});
