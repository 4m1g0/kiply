// Timeline view: pure logic (week, dots, contexts in a selection, ranges, stats, partition) and a render test
// against fake fetch + fake DOM. Run: node --test tests/js/view-timeline.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const T = await import('../../kiply/web/views/timeline.js');
const UI = await import('../../kiply/web/ui.js');

const ts = (s) => new Date(s).getTime() / 1000;
const DAY = '2026-11-30'; // a Monday, always in the past
const at = (hhmm) => ts(`${DAY}T${hhmm}:00`);

const slice = (a, b, over = {}) => ({
  start: at(a),
  end: at(b),
  seconds: at(b) - at(a),
  track: 'foreground',
  kind: 'active',
  app: 'vscode',
  label: 'VS Code · atlas',
  ctx_key: 'vscode|project=atlas',
  title: 'main.c - atlas - Visual Studio Code',
  facets: { app: 'vscode', project: 'atlas', branch: 'task/apex-17-x' },
  assignment: null,
  pushed: false,
  billable: true,
  ...over,
});

const RULE = { source: 'rule', rule_id: 3, rule_name: 'Atlas backend', manual_id: null, push_id: null, action: 'assign', wp_id: 1234, wp_key: 'APEX-17', wp_label: '#1234 Add CSV export to reports' };

function fixtureDay() {
  const slices = [
    slice('09:00', '10:00', { assignment: RULE }),
    slice('10:00', '10:20', { kind: 'idle', app: 'idle', label: 'Idle', ctx_key: 'idle', title: null, facets: { app: 'idle' }, billable: false }),
    slice('10:20', '11:20', { app: 'chrome', label: 'Chrome · github.com', ctx_key: 'chrome|domain=github.com', facets: { app: 'chrome', domain: 'github.com' } }),
    slice('11:20', '11:50', { track: 'meeting', app: 'meeting', label: 'Meeting · Weekly sync', ctx_key: 'meeting|teams|Weekly sync', facets: { app: 'meeting', meeting: 'Weekly sync' } }),
    slice('12:00', '12:30', { label: 'Kiply (not counted)', ctx_key: 'kiply', app: 'other' }),
  ];
  return {
    date: DAY,
    timezone: 'Europe/Madrid',
    first_ts: at('09:00'),
    last_ts: at('12:30'),
    dismissed: false,
    slices,
    meetings: [{ id: 9, start: at('11:20'), end: at('11:50'), seconds: 1800, title: 'Weekly sync', app: 'teams', evidence: ['title', 'mic'], weak: false, assignment: null, pushed_s: 0 }],
    open_windows: [],
    open_tabs: [{ instance: 'i', window_id: 1, type: 'normal', domains: [{ domain: 'github.com', count: 6, audible: false, focused_s: 1200, titles: [] }] }],
    evidence: [{ ts: at('09:30'), kind: 'commit', label: 'a1b2c3 [APEX-17] Add CSV export', repo: 'atlas', wp_hints: [{ kind: 'key', value: 'APEX-17', source: 'commit' }] }],
    quality: { gaps: [{ start: at('11:50'), end: at('12:00'), reason: 'no_data' }], chrome_without_site_s: 600 },
    totals: { tracked_s: 9000, active_s: 7800, billable_s: 7800, assigned_s: 3600, unassigned_s: 4200, ignored_s: 0, idle_s: 1200, locked_s: 0, meeting_s: 1800, pushed_s: 0, pushable_s: 3600 },
    by_wp: [{ wp_id: 1234, label: '#1234 Add CSV export to reports', seconds: 3600, pushed_s: 0 }],
    by_app: [{ app: 'vscode', label: 'VS Code', seconds: 3600 }, { app: 'chrome', label: 'Chrome', seconds: 3600 }],
  };
}

// ------------------------------------------------------------------------------------------ pure logic

test('week helpers honour the week start preference', () => {
  assert.deepEqual(T.weekDaysOf('2026-12-03'), ['2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05', '2026-12-06']);
  assert.equal(T.weekStartOf('2026-12-03', false), '2026-11-29'); // Sunday first
  assert.equal(T.weekStartOf('2026-11-29', false), '2026-11-29'); // a Sunday starts its own week
  assert.equal(T.weekStartOf('2026-11-29', true), '2026-11-23'); // ...but ends the previous Monday week
  assert.equal(T.weekDaysOf('2026-12-03').length, 7);
});

test('dayDots light a dot only for at least a minute of that state', () => {
  assert.deepEqual(T.dayDots({ tracked_s: 100, assigned_s: 59, unassigned_s: 60, pushed_s: 0 }), { assigned: false, unassigned: true, pushed: false, empty: false });
  assert.deepEqual(T.dayDots({ tracked_s: 5000, assigned_s: 3600, pushed_s: 3600, unassigned_s: 0 }), { assigned: false, unassigned: false, pushed: true, empty: false }, 'pushed time is not "assigned, pending"');
  assert.deepEqual(T.dayDots({ tracked_s: 5000, assigned_s: 4000, pushed_s: 1000, unassigned_s: 100 }), { assigned: true, unassigned: true, pushed: true, empty: false });
  assert.equal(T.dayDots({}).empty, true);
  assert.match(T.dayAriaLabel('2026-12-03', { tracked_s: 5000, assigned_s: 4000, pushed_s: 1000, unassigned_s: 100, dismissed: true }), /1h 23m tracked.*50m assigned.*2m unassigned.*17m pushed.*dismissed/);
  assert.match(T.dayAriaLabel('2026-12-03', null), /Thu 3 Dec 2026/);
});

test('isGenericCall only flags the bare meeting title "Call"', () => {
  assert.equal(T.isGenericCall({ track: 'meeting', label: 'Meeting · Call' }), true);
  assert.equal(T.isGenericCall({ track: 'meeting', label: 'call' }), true);
  assert.equal(T.isGenericCall({ track: 'meeting', label: 'Meeting · Call with Ana' }), false);
  assert.equal(T.isGenericCall({ track: 'foreground', label: 'Call' }), false);
  assert.equal(T.isGenericCall(null), false);
});

test('contextsInRange: seconds per context, shares, >= 15 % pre-ticked, idle/own UI excluded, clipped to the range', () => {
  const day = fixtureDay();
  const { contexts, activeSeconds } = T.contextsInRange(day.slices, at('09:00'), at('11:50'));
  assert.equal(activeSeconds, 3600 + 3600 + 1800); // idle (20 min) excluded
  // vscode and chrome tie at an hour each: the tie is broken by label, so the order is stable between reloads
  assert.deepEqual(contexts.map((c) => c.ctx_key), ['chrome|domain=github.com', 'vscode|project=atlas', 'meeting|teams|Weekly sync']);
  assert.deepEqual(contexts.map((c) => c.checked), [true, true, true]); // 40 % / 40 % / 20 %
  assert.ok(Math.abs(contexts[0].share - 3600 / 9000) < 1e-9);
  // clipped: 10 min of vscode, 50 min of chrome
  const part = T.contextsInRange(day.slices, at('09:50'), at('10:50'));
  assert.deepEqual(part.contexts.map((c) => [c.ctx_key, c.seconds]), [['chrome|domain=github.com', 1800], ['vscode|project=atlas', 600]]);
  // 2 min of vscode against 40 min of chrome is 4.8 %: listed, but not pre-ticked; the busy context is
  const small = T.contextsInRange(day.slices, at('09:58'), at('11:00'));
  assert.deepEqual(small.contexts.map((c) => [c.ctx_key.split('|')[0], c.checked]), [['chrome', true], ['vscode', false]]);
  assert.ok(small.contexts[1].share < 0.15);
  const empty = T.contextsInRange(day.slices, at('10:00'), at('10:20'));
  assert.deepEqual(empty, { contexts: [], activeSeconds: 0 });
  const own = T.contextsInRange(day.slices, at('12:00'), at('12:30'));
  assert.equal(own.contexts.length, 0, "Kiply's own UI is not assignable");
});

test('contextsInRange never pre-ticks private time or the generic Call', () => {
  const slices = [
    slice('09:00', '10:00', { app: 'private', label: 'Private', ctx_key: 'private', facets: { app: 'private' } }),
    slice('10:00', '11:00', { track: 'meeting', app: 'meeting', label: 'Meeting · Call', ctx_key: 'meeting|teams|Call' }),
    slice('11:00', '12:00', {}),
  ];
  const { contexts } = T.contextsInRange(slices, at('09:00'), at('12:00'));
  const by = Object.fromEntries(contexts.map((c) => [c.ctx_key, c.checked]));
  assert.deepEqual(by, { private: false, 'meeting|teams|Call': false, 'vscode|project=atlas': true });
});

test('rangesFromSelection clips to the selection, merges per track and skips idle and own UI', () => {
  const day = fixtureDay();
  const r = T.rangesFromSelection(day.slices, at('09:30'), at('11:40'));
  assert.deepEqual(r, [
    { start: at('09:30'), end: at('10:00'), track: 'foreground' },
    { start: at('10:20'), end: at('11:20'), track: 'foreground' },
    { start: at('11:20'), end: at('11:40'), track: 'meeting' },
  ]);
  // contiguous slices of the same track merge even when the context differs
  const two = [slice('09:00', '09:30', {}), slice('09:30', '10:00', { app: 'chrome', ctx_key: 'chrome|domain=x', label: 'x' })];
  assert.deepEqual(T.rangesFromSelection(two, at('09:00'), at('10:00')), [{ start: at('09:00'), end: at('10:00'), track: 'foreground' }]);
  assert.deepEqual(T.rangesFromSelection(day.slices, at('12:00'), at('12:30')), []);
  assert.deepEqual(T.rangesFromSelection(day.slices, at('10:00'), at('10:20')), []);
});

test('selectionStats separates active, idle, locked and no-data time (gaps counted once)', () => {
  const day = fixtureDay();
  day.quality.gaps.push({ start: at('11:55'), end: at('12:10'), reason: 'no_data' }); // overlaps the first gap
  day.slices.push(slice('12:30', '12:40', { kind: 'locked', app: 'locked', ctx_key: 'locked', label: 'Locked', billable: false }));
  const s = T.selectionStats(day, at('09:00'), at('12:40'));
  assert.equal(s.idle, 1200);
  assert.equal(s.locked, 600);
  assert.equal(s.nodata, 20 * 60); // 11:50-12:10, the overlap is not counted twice
  assert.equal(s.active, 3600 + 3600 + 1800);
  assert.equal(s.assigned, 3600);
  assert.equal(s.unassigned, 3600 + 1800);
  assert.equal(s.blockable, 1200 + 600 + 1200);
  const narrow = T.selectionStats(day, at('11:55'), at('12:00'));
  assert.equal(narrow.nodata, 300);
  assert.equal(narrow.total, 300);
});

test('lockedUnderBlock counts the locked seconds under a manual block only, clipped to the block', () => {
  const day = { slices: [slice('09:50', '10:10', { kind: 'locked', app: 'locked' }), slice('10:10', '10:40', { kind: 'active' }), slice('10:40', '11:30', { kind: 'locked', app: 'locked' })] };
  const block = { app: 'manual', start: at('10:00'), end: at('11:00') };
  assert.equal(T.lockedUnderBlock(day, block), 10 * 60 + 20 * 60, 'ten minutes at the start and twenty at the end, nothing outside the block');
  assert.equal(T.lockedUnderBlock(day, { ...block, app: 'teams' }), 0, 'detected meetings are not blocks of the user');
  assert.equal(T.lockedUnderBlock(day, null), 0);
  assert.equal(T.lockedUnderBlock({}, block), 0);
});

test('indexClauses and contextDescriptors turn the activities tree into dialog descriptors', () => {
  const tree = {
    groups: [
      { app: 'vscode', nodes: [{ id: 'vscode|project=atlas', ctx_key: 'vscode|project=atlas', label: 'VS Code · atlas', clause: { app: 'vscode', project: 'atlas' }, children: [{ clause: { app: 'vscode', project: 'atlas', branch: 'b' } }] }] },
      { app: 'meeting', nodes: [{ id: 'meeting|teams|Weekly sync', ctx_key: 'meeting|teams|Weekly sync', label: 'Meeting · Weekly sync', clause: { app: 'meeting', meeting: { op: 'contains', value: 'Weekly sync' } } }] },
    ],
  };
  const idx = T.indexClauses(tree);
  assert.equal(idx.size, 2, 'only context level nodes are indexed');
  const day = fixtureDay();
  const { contexts } = T.contextsInRange(day.slices, at('09:00'), at('12:00'));
  const { descriptors, missing } = T.contextDescriptors(contexts, idx);
  assert.deepEqual(descriptors.map((d) => d.label), ['VS Code · atlas', 'Meeting · Weekly sync']);
  assert.deepEqual(missing.map((m) => m.ctx_key), ['chrome|domain=github.com']);
  assert.deepEqual(descriptors[0], { clause: { app: 'vscode', project: 'atlas' }, label: 'VS Code · atlas', seconds: 3600, checked: true });
  assert.equal(T.indexClauses(null).size, 0);
});

test('partitionParts add up to the tracked time and pushed is part of assigned', () => {
  const t = fixtureDay().totals;
  const parts = T.partitionParts({ ...t, pushed_s: 1000 });
  assert.deepEqual(parts.map((p) => p.key), ['pushed', 'assigned', 'unassigned', 'ignored', 'locked', 'idle']);
  assert.equal(parts.reduce((a, p) => a + p.value, 0), t.tracked_s);
  assert.equal(parts.find((p) => p.key === 'assigned').value, 2600);
  assert.equal(T.partitionParts({}).every((p) => p.value === 0), true);
});

test('legendItems lists only what is on screen, in the fixed app order, with the lane encodings', () => {
  const items = T.legendItems(fixtureDay());
  const labels = items.map((i) => i.label);
  assert.deepEqual(labels.slice(0, 2), ['VS Code', 'Chrome']);
  assert.ok(labels.includes('Idle'));
  assert.equal(labels.filter((l) => l === 'Meeting').length, 1, 'one swatch and one name for the meeting colour');
  assert.ok(!labels.includes('Meetings'));
  assert.ok(labels.includes('Commit'));
  assert.ok(labels.some((l) => /No data/.test(l)));
  assert.ok(labels.some((l) => /^Assignment: Unassigned$/.test(l)));
  assert.ok(!labels.includes('Locked'));
  assert.ok(!labels.includes('Private'));
  const empty = T.legendItems({ slices: [], meetings: [], quality: { gaps: [] }, evidence: [] });
  assert.deepEqual(empty, []);
});

test('legendItems names IDEs and mail clients, never "Other apps", in the colour of their family', () => {
  const day = fixtureDay();
  day.slices = [
    slice('09:00', '10:00', { app: 'ide', label: 'PyCharm · atlas', ctx_key: 'ide|project=atlas', facets: { app: 'ide', project: 'atlas' } }),
    slice('10:00', '10:30', { app: 'thunderbird', label: 'Thunderbird · Mail', ctx_key: 'thunderbird|section=mail', facets: { app: 'thunderbird', section: 'mail' } }),
    slice('10:30', '11:00', { app: 'gmail', label: 'Gmail · Mail', ctx_key: 'gmail|section=mail', facets: { app: 'gmail', section: 'mail' } }),
  ];
  const items = T.legendItems(day);
  const labels = items.map((i) => i.label);
  assert.ok(labels.includes('IDEs'), labels.join());
  assert.ok(labels.includes('Thunderbird') && labels.includes('Gmail'), labels.join());
  assert.ok(!labels.includes('Other apps'), labels.join());
  const color = (l) => items.find((i) => i.label === l).color;
  assert.equal(color('IDEs'), 'var(--ch-cat-1)'); // the colour of VS Code
  assert.equal(color('Gmail'), color('Thunderbird'));
});

test('chromeBanner appears from one minute; blockSuggestions keeps only well-formed calendar blocks', () => {
  assert.equal(T.chromeBanner({ chrome_without_site_s: 59 }), null);
  assert.deepEqual(T.chromeBanner({ chrome_without_site_s: 600 }), { seconds: 600 });
  assert.equal(T.chromeBanner(undefined), null);
  const out = T.blockSuggestions({ suggestions: [{ kind: 'block', start: 10, end: 20, title: 'Weekly' }, { kind: 'block', start: 20, end: 10 }, { kind: 'context', start: 1, end: 2 }, { kind: 'block', start: 'x', end: 5 }] });
  assert.deepEqual(out, [{ start: 10, end: 20, title: 'Weekly' }]);
  assert.deepEqual(T.blockSuggestions(null), []);
});

test('tooltipRowsFor: value first, assignment state, meeting, gap and commits', () => {
  const day = fixtureDay();
  const info = { slice: day.slices[0], meeting: day.meetings[0], gap: { start: 0, end: 600 }, evidence: day.evidence };
  const rows = T.tooltipRowsFor(info);
  assert.equal(rows[0].value, '1h 00m');
  assert.match(rows[0].label, /VS Code · atlas · 09:00–10:00/);
  assert.equal(rows[1].value, 'Assigned');
  assert.equal(rows[1].label, '#1234 Add CSV export to reports');
  assert.ok(rows.some((r) => /Meeting · Weekly sync/.test(r.label)));
  assert.ok(rows.some((r) => /No data/.test(r.label)));
  assert.ok(rows.some((r) => r.value === 'commit'));
  const idle = T.tooltipRowsFor({ slice: day.slices[1], evidence: [] });
  assert.equal(idle.length, 1, 'idle time has no assignment row');
});

test('runRows: one row per merged run, in order', () => {
  const rows = T.runRows(fixtureDay().slices);
  assert.equal(rows.length, 5);
  assert.equal(rows[0].state, 'assigned');
  assert.equal(rows[1].state, 'idle');
});

// ------------------------------------------------------------------------------------------ render

function setup({ day = DAY, dayPayload = fixtureDay(), extraRoutes = {} } = {}) {
  resetBody();
  UI.state.day = day;
  UI.state.status = { openproject: { base_url: 'https://op.example.com' } };
  const posts = [];
  const calls = installFetch({
    'GET /api/day': () => dayPayload,
    'GET /api/days': (q) => ({ days: [{ date: DAY, tracked_s: 9000, assigned_s: 3600, unassigned_s: 4200, ignored_s: 0, idle_s: 1200, meeting_s: 1800, pushed_s: 0, pushable_s: 3600, is_weekend: false, dismissed: false }, { date: '2026-12-01', tracked_s: 0, assigned_s: 0, unassigned_s: 0, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 0, is_weekend: false, dismissed: true }, { date: '2026-12-02', tracked_s: 7200, assigned_s: 7200, unassigned_s: 0, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 7200, pushable_s: 0, is_weekend: false, dismissed: false }] }),
    'GET /api/settings': () => ({ ui: { week_starts_monday: true } }),
    'GET /api/suggestions': () => ({ suggestions: [{ kind: 'block', start: at('11:50'), end: at('12:00'), title: 'Standup <b>x</b>' }] }),
    'GET /api/activities': () => ({
      groups: [
        { app: 'vscode', nodes: [{ id: 'vscode|project=atlas', ctx_key: 'vscode|project=atlas', label: 'VS Code · atlas', clause: { app: 'vscode', project: 'atlas' }, children: [] }] },
        { app: 'chrome', nodes: [{ id: 'chrome|domain=github.com', ctx_key: 'chrome|domain=github.com', label: 'github.com', clause: { app: 'chrome', domain: 'github.com' }, children: [] }] },
        { app: 'meeting', nodes: [{ id: 'meeting|teams|Weekly sync', ctx_key: 'meeting|teams|Weekly sync', label: 'Meeting · Weekly sync', clause: { app: 'meeting', meeting: { op: 'contains', value: 'Weekly sync' } }, children: [] }] },
      ],
    }),
    'GET /api/open': () => ({ ts: at('10:00'), groups: [{ app: 'chrome', label: 'Chrome', items: [{ id: 'w1', label: 'github.com', clause: { app: 'chrome', domain: 'github.com' }, count: 6 }] }] }),
    'POST /api/days/2026-11-30/dismiss': (q, body) => { posts.push(['dismiss', body]); return { ok: true }; },
    'POST /api/unassign': (q, body) => { posts.push(['unassign', body]); return { removed: 1 }; },
    'POST /api/assign': (q, body) => { posts.push(['assign', body]); return { created_manual_ids: [8] }; },
    ...extraRoutes,
  });
  const captured = { assign: [], block: [], navs: [], toasts: [], downloads: [], confirms: [], announce: 0 };
  Object.assign(T.deps, {
    openAssignDialog: async (args) => { captured.assign.push(args); return { changed: true }; },
    openBlockDialog: async (args) => { captured.block.push(args); return { changed: false }; },
    confirmDialog: async (args) => { captured.confirms.push(args); return true; },
    toast: (m, o) => { captured.toasts.push([m, o]); return { dismiss() {} }; },
    navigate: (h) => captured.navs.push(h),
    downloadFile: async (path, query, name) => { captured.downloads.push([path, query, name]); return 'file.csv'; },
    announceChange: () => { captured.announce += 1; },
  });
  return { calls, captured, posts };
}

async function mount(opts) {
  const ctx = setup(opts);
  T._resetWeekPref();
  T._resetWeekCache();
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  const view = T.default;
  await view.render(container, {});
  return { ...ctx, container, view };
}

const text = (n) => n.textContent;
const byClass = (root, cls) => findAll(root, (n) => (n.attrs.get('class') || '').split(/\s+/).includes(cls));
const buttons = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.includes(label));

test('render: header, week strip with status dots, tiles, chart, legend, bars and open windows all appear', async () => {
  const { container, view, calls } = await mount();
  try {
    assert.equal(container.querySelector('h1').textContent, 'Mon 30 Nov 2026');
    const days = byClass(container, 'tl-day');
    assert.equal(days.length, 7);
    assert.equal(days[0].getAttribute('aria-current'), 'date');
    assert.match(days[0].getAttribute('aria-label'), /2h 30m tracked/);
    assert.match(days[1].getAttribute('class'), /is-dismissed/);
    assert.equal(byClass(days[2], 'tl-dot-pushed').length, 1);
    assert.equal(byClass(days[0], 'tl-dot-unassigned').length, 1);
    assert.equal(byClass(days[0], 'tl-dot-assigned').length, 1);
    const tiles = byClass(container, 'tile');
    assert.equal(tiles.length, 6);
    assert.match(text(tiles[0]), /Tracked.*2h 30m/);
    assert.match(tiles[2].getAttribute('class'), /tile-warn/);
    assert.ok(container.querySelector('svg'), 'the lanes');
    assert.ok(findAll(container, (n) => n.tagName === 'rect').length > 5);
    assert.ok(text(container).includes('Chrome was in front for 10m without site information'));
    assert.ok(byClass(container, 'ch-legend').length >= 1);
    assert.equal(byClass(container, 'ch-bar-row').length, 3, 'one work package + two apps');
    assert.ok(text(container).includes('Browser sites seen on Mon 30 Nov'));
    // the table twin lists every run
    assert.ok(findAll(container, (n) => n.tagName === 'TR').length >= 6);
    // open windows panel loaded its snapshot
    assert.ok(calls.some((c) => c.path === '/api/open'));
    assert.ok(text(container).includes('github.com'));
    // calendar suggestion text is escaped, never markup
    assert.ok(text(container).includes('Standup <b>x</b>'));
    assert.equal(findAll(container, (n) => n.tagName === 'B').length, 0);
    // requests carried the token and the right queries
    const dayCall = calls.find((c) => c.path === '/api/day');
    assert.deepEqual(dayCall.query, { date: DAY });
    const weekCall = calls.find((c) => c.path === '/api/days');
    assert.deepEqual(weekCall.query, { from: '2026-11-30', to: '2026-12-06' });
    assert.match(dayCall.headers.Authorization, /^Bearer t+$/);
  } finally {
    view.destroy();
  }
});

test('render: a day without data shows the empty state instead of lanes', async () => {
  const empty = { ...fixtureDay(), slices: [], meetings: [], evidence: [], first_ts: null, last_ts: null, quality: { gaps: [], chrome_without_site_s: 0 }, totals: {}, by_wp: [], by_app: [] };
  const { container, view } = await mount({ dayPayload: empty });
  try {
    assert.ok(text(container).includes('Nothing was tracked on this day'));
    const wrap = container.querySelector('.ch-tl');
    assert.equal(wrap.hidden, true);
  } finally {
    view.destroy();
  }
});

test('render: day navigation goes through the router with ?date= and never past today', async () => {
  const { container, view, captured } = await mount();
  try {
    buttons(container, '‹').find((b) => b.getAttribute('aria-label') === 'Previous day').click();
    assert.equal(captured.navs.at(-1), '#/timeline?date=2026-11-29');
    findAll(container, (n) => n.getAttribute && n.getAttribute('aria-label') === 'Next day')[0].click();
    assert.equal(captured.navs.at(-1), '#/timeline?date=2026-12-01');
    buttons(container, 'Today')[0].click();
    assert.equal(captured.navs.at(-1), `#/timeline?date=${UI.todayStr()}`);
    view._session().goTo('2099-01-01');
    assert.equal(captured.navs.at(-1), `#/timeline?date=${UI.todayStr()}`, 'the future is clamped to today');
    view._session().goTo('not-a-day');
    assert.equal(captured.navs.length, 4, 'garbage is ignored');
    byClass(container, 'tl-day')[2].click();
    assert.equal(captured.navs.at(-1), '#/timeline?date=2026-12-02');
  } finally {
    view.destroy();
  }
});

test('render: selecting a range shows the contexts and Assign hands exact ranges + descriptors to the dialog', async () => {
  const { container, view, captured } = await mount();
  try {
    const sess = view._session();
    sess.setSelection({ start: at('09:30'), end: at('11:40') });
    const panel = container.querySelector('.tl-sel');
    assert.equal(panel.hidden, false);
    assert.match(text(panel), /Selection 09:30–11:40 · 2h 10m/);
    assert.match(text(panel), /VS Code · atlas/);
    assert.match(text(panel), /20m idle/);
    assert.ok(buttons(panel, 'Add as work or meeting block').length === 1, 'idle inside the range offers a block');
    const result = await view.assignSelection();
    assert.equal(result.changed, true);
    const args = captured.assign.at(-1);
    assert.equal(args.ranges.length, 3);
    assert.deepEqual(args.ranges.map((r) => r.track), ['foreground', 'foreground', 'meeting']);
    // shares 27 % / 55 % / 18 %: all at or above 15 %, so all pre-ticked
    assert.deepEqual(args.clauses.map((c) => [c.label, c.checked, c.seconds]).sort(), [['Chrome · github.com', true, 3600], ['Meeting · Weekly sync', true, 1200], ['VS Code · atlas', true, 1800]]);
    assert.deepEqual(args.scope, { from: DAY, to: DAY });
    assert.equal(args.defaults.persist, true);
    assert.equal(args.seconds, 30 * 60 + 60 * 60 + 20 * 60);
    assert.match(args.label, /09:30–11:40/);
    // the dialog reported a change: the selection is cleared and the day reloaded
    assert.equal(sess.selection, null);
    assert.match(text(container.querySelector('.tl-sel')), /Whole day/, 'nothing selected any more: the day is listed again');
  } finally {
    view.destroy();
  }
});

test('render: Ignore opens the dialog in ignore mode; a selection of idle time only offers a block, not assignment', async () => {
  const { container, view, captured } = await mount();
  try {
    const sess = view._session();
    sess.setSelection({ start: at('09:00'), end: at('10:00') });
    await sess.assignSelection({ action: 'ignore' });
    assert.equal(captured.assign.at(-1).defaults.action, 'ignore');
    sess.setSelection({ start: at('10:00'), end: at('10:20') });
    const panel = container.querySelector('.tl-sel');
    const assignBtn = buttons(panel, 'Assign to work package')[0];
    assert.equal(assignBtn.hasAttribute('disabled'), true);
    assert.match(text(panel), /no active time/);
    const before = captured.assign.length;
    const r = await view.assignSelection();
    assert.equal(r.changed, false);
    assert.equal(captured.assign.length, before, 'nothing is sent to the dialog');
    buttons(panel, 'Add as work or meeting block')[0].click();
    assert.deepEqual(captured.block.at(-1), { start: at('10:00'), end: at('10:20') });
  } finally {
    view.destroy();
  }
});

test('render: with no selection the "a" key says what to do instead of assigning the whole day', async () => {
  const { view, captured } = await mount();
  try {
    const r = await view.assignSelection();
    assert.equal(r.changed, false);
    assert.match(captured.toasts.at(-1)[0], /Tick the activities to assign, or select a stretch of time/);
    assert.equal(captured.assign.length, 0);
  } finally {
    view.destroy();
  }
});

test('render: a generic Call is passed unticked and a failed activities lookup still allows a range assignment', async () => {
  const day = fixtureDay();
  day.slices = [slice('09:00', '10:00', { track: 'meeting', app: 'meeting', label: 'Meeting · Call', ctx_key: 'meeting|teams|Call' })];
  const { view, captured } = await mount({ dayPayload: day, extraRoutes: { 'GET /api/activities': () => ({ __status: 500, json: { error: { code: 'boom', message: 'boom' } } }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('09:00'), end: at('10:00') });
    await sess.assignSelection();
    const args = captured.assign.at(-1);
    assert.deepEqual(args.clauses, []);
    assert.equal(args.defaults.persist, false);
    assert.equal(args.ranges.length, 1);
    assert.ok(captured.toasts.some(([m]) => /cannot become a rule|Could not load the recurring contexts/.test(m)));
  } finally {
    view.destroy();
  }
});

test('render: slice details name the rule (with an Edit link) and the work package; manual ones can be removed with Undo', async () => {
  const day = fixtureDay();
  day.slices[2] = { ...day.slices[2], assignment: { source: 'manual', manual_id: 5, action: 'assign', wp_id: 99, wp_label: '#99 Manual one' } };
  const { container, view, captured, posts } = await mount({ dayPayload: day });
  try {
    const sess = view._session();
    sess.detailInfo = { slice: day.slices[0], meeting: null, gap: null, evidence: [] };
    sess.renderDetails();
    const det = container.querySelector('.tl-details');
    assert.match(text(det), /Assigned by rule #3 Atlas backend/);
    const edit = findAll(det, (n) => n.tagName === 'A' && /Edit rule #3/.test(n.textContent))[0];
    assert.equal(edit.getAttribute('href'), '#/rules?edit=3');
    const wp = findAll(det, (n) => n.tagName === 'A' && /#1234/.test(n.textContent))[0];
    assert.equal(wp.getAttribute('href'), 'https://op.example.com/work_packages/1234');
    assert.equal(wp.getAttribute('rel'), 'noopener noreferrer');
    assert.match(text(det), /Window\s*main\.c/);
    // manual
    sess.detailInfo = { slice: day.slices[2], meeting: null, gap: null, evidence: [] };
    sess.renderDetails();
    const remove = buttons(container.querySelector('.tl-details'), 'Remove manual assignment')[0];
    remove.click();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(captured.confirms.at(-1).danger, true);
    assert.deepEqual(posts.at(-1), ['unassign', { ranges: [{ start: day.slices[2].start, end: day.slices[2].end, track: 'foreground' }] }]);
    const t = captured.toasts.at(-1);
    assert.equal(t[1].actionLabel, 'Undo');
    await t[1].onAction();
    assert.deepEqual(posts.at(-1), ['assign', { ranges: [{ start: day.slices[2].start, end: day.slices[2].end, track: 'foreground' }], action: 'assign', persist: false, wp: { id: 99 } }], 'Undo re-creates the manual assignment');
  } finally {
    view.destroy();
  }
});

test('render: weak meetings and manual blocks get their notices and actions in the details', async () => {
  const day = fixtureDay();
  day.meetings = [{ id: 11, start: at('11:20'), end: at('11:50'), seconds: 1800, title: 'Call', app: 'teams', evidence: ['mic', 'speaker'], weak: true }, { id: 12, start: at('13:00'), end: at('13:30'), seconds: 1800, title: 'Lunch with client', app: 'manual', evidence: ['manual'], weak: false }];
  const { container, view, captured } = await mount({ dayPayload: day, extraRoutes: { 'DELETE /api/meetings/12': () => ({ ok: true }) } });
  try {
    const sess = view._session();
    sess.detailInfo = { slice: null, meeting: day.meetings[0], gap: null, evidence: [] };
    sess.renderDetails();
    const det = container.querySelector('.tl-details');
    assert.match(text(det), /Weak evidence/);
    assert.match(text(det), /generic/);
    assert.equal(buttons(det, 'Delete this block').length, 0, 'detected meetings cannot be deleted');
    sess.detailInfo = { slice: null, meeting: day.meetings[1], gap: null, evidence: [] };
    sess.renderDetails();
    const del = buttons(container.querySelector('.tl-details'), 'Delete this block')[0];
    del.click();
    await new Promise((r) => setTimeout(r, 20));
    assert.match(captured.toasts.at(-1)[0], /Block deleted/);
  } finally {
    view.destroy();
  }
});

test('render: a meeting lists what was in front during it, and a slice of it says it is assigned with the meeting (SPEC 5.4)', async () => {
  const day = fixtureDay();
  const nested = { app: 'vscode', label: 'VS Code · atlas', ctx_key: 'vscode|project=atlas' };
  day.slices[3] = { ...day.slices[3], nested };
  day.meetings[0] = { ...day.meetings[0], nested: [{ ...nested, seconds: 1500 }, { app: 'chrome', label: 'Chrome · github.com', ctx_key: 'chrome|domain=github.com', seconds: 300 }] };
  const { container, view } = await mount({ dayPayload: day });
  try {
    const sess = view._session();
    sess.detailInfo = { slice: day.slices[3], meeting: day.meetings[0], gap: null, evidence: [] };
    sess.renderDetails();
    const det = text(container.querySelector('.tl-details'));
    assert.match(det, /In front: VS Code · atlas\. This time is part of the meeting and is assigned with it, never on its own/);
    assert.match(det, /Also in front during the meeting \(included in it, assigned with it\)/);
    assert.ok(det.includes('Chrome · github.com') && det.includes('25m'), det);
  } finally {
    view.destroy();
  }
  const rows = T.tooltipRowsFor({ slice: day.slices[3], meeting: null, gap: null, evidence: [] });
  assert.deepEqual(rows.map((r) => r.value).slice(0, 2), ['30m', 'In front']);
  assert.equal(rows[1].label, 'VS Code · atlas (included in the meeting)');
  assert.equal(T.runRows([day.slices[3]])[0].label, 'VS Code · atlas (in Meeting · Weekly sync)');
  const only = { ...fixtureDay(), slices: [day.slices[3]], meetings: [] };
  assert.ok(T.legendItems(only).some((i) => i.label === 'VS Code'), 'the colour of what was in front is in the legend');
});

const LOCKED = { kind: 'locked', app: 'locked', label: 'Locked', ctx_key: 'locked', title: null, facets: { app: 'locked' }, billable: false, track: 'foreground' };
const MANUAL_BLOCK = (a, b, over = {}) => ({ id: 12, start: at(a), end: at(b), seconds: at(b) - at(a), title: 'Lunch with client', app: 'manual', evidence: ['manual'], weak: false, ...over });

test('render: a manual block over locked time says how much of it is locked and never counts (D1)', async () => {
  const day = fixtureDay();
  day.slices.push(
    slice('13:00', '13:10', { track: 'meeting', app: 'meeting', label: 'Meeting · Lunch with client', ctx_key: 'meeting|manual|Lunch with client', facets: { app: 'meeting' } }),
    slice('13:10', '13:25', LOCKED),
    slice('13:25', '13:30', { track: 'meeting', app: 'meeting', label: 'Meeting · Lunch with client', ctx_key: 'meeting|manual|Lunch with client', facets: { app: 'meeting' } }),
    slice('16:00', '16:10', LOCKED),
  );
  day.meetings = [MANUAL_BLOCK('13:00', '13:30'), MANUAL_BLOCK('14:00', '14:30', { id: 13, title: 'Clean one' })];
  const { container, view } = await mount({ dayPayload: day });
  try {
    const sess = view._session();
    sess.detailInfo = { slice: null, meeting: day.meetings[0], gap: null, evidence: [] };
    sess.renderDetails();
    const det = container.querySelector('.tl-details');
    assert.match(text(det), /15m of this block is locked time/);
    assert.match(text(det), /never counts/i);
    assert.equal(byClass(det, 'notice-warn').length, 1);
    // the locked stretch itself points at the block that covers it
    sess.detailInfo = { slice: day.slices.at(-3), meeting: day.meetings[0], gap: null, evidence: [] };
    sess.renderDetails();
    const lockedDet = text(container.querySelector('.tl-details'));
    assert.match(lockedDet, /Locked time is never billable and cannot be assigned/);
    assert.match(lockedDet, /Lunch with client/, 'it names the block that covers it');
    assert.match(lockedDet, /does not make it count/);
    // a block with no locked time, and plain locked time outside any block, show nothing of the kind
    sess.detailInfo = { slice: null, meeting: day.meetings[1], gap: null, evidence: [] };
    sess.renderDetails();
    assert.doesNotMatch(text(container.querySelector('.tl-details')), /locked/i);
    sess.detailInfo = { slice: day.slices.at(-1), meeting: null, gap: null, evidence: [] };
    sess.renderDetails();
    assert.doesNotMatch(text(container.querySelector('.tl-details')), /does not make it count/);
  } finally {
    view.destroy();
  }
});

test('render: Dismiss day posts, shows an Undo toast, and the restore path posts false', async () => {
  const { container, view, captured, posts } = await mount();
  try {
    buttons(container, 'Dismiss day')[0].click();
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(posts.at(-1), ['dismiss', { dismissed: true }]);
    const toast = captured.toasts.at(-1);
    assert.equal(toast[1].actionLabel, 'Undo');
    await toast[1].onAction();
    assert.deepEqual(posts.at(-1), ['dismiss', { dismissed: false }]);
    assert.ok(captured.announce >= 2);
  } finally {
    view.destroy();
  }
});

test('render: Export menu downloads the day or the week through the authenticated download helper', async () => {
  const { container, view, captured } = await mount();
  try {
    const exportBtn = buttons(container, 'Export')[0];
    exportBtn.click();
    assert.equal(exportBtn.getAttribute('aria-expanded'), 'true');
    const items = findAll(container, (n) => n.getAttribute && n.getAttribute('role') === 'menuitem');
    assert.deepEqual(items.map((i) => i.textContent), ['This day as CSV', 'This day as JSON', 'This week as CSV', 'This week as JSON']);
    items[0].click();
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(captured.downloads.at(-1).slice(0, 2), ['/api/export', { from: DAY, to: DAY, format: 'csv' }]);
    assert.equal(exportBtn.getAttribute('aria-expanded'), 'false');
    exportBtn.click();
    findAll(container, (n) => n.getAttribute && n.getAttribute('role') === 'menuitem')[3].click();
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(captured.downloads.at(-1).slice(0, 2), ['/api/export', { from: '2026-11-30', to: '2026-12-06', format: 'json' }]);
  } finally {
    view.destroy();
  }
});

test('render: the viewed day polls every 15 s only when it is today, and destroy stops everything', async () => {
  const realSet = globalThis.setInterval;
  const realClear = globalThis.clearInterval;
  const timers = new Map();
  let id = 0;
  globalThis.setInterval = (fn, ms) => { id += 1; timers.set(id, { fn, ms }); return id; };
  globalThis.clearInterval = (i) => timers.delete(i);
  try {
    const today = UI.todayStr();
    const payload = { ...fixtureDay(), date: today };
    const { container, view, calls } = await mount({ day: today, dayPayload: payload });
    const polls = [...timers.values()].filter((t) => t.ms === 15000);
    assert.equal(polls.length, 1);
    assert.match(text(container.querySelector('.tl-updated')), /updated \d\d:\d\d:\d\d · refreshes every 15 s/);
    assert.ok(container.querySelector('.tl-updated').getAttribute('class').includes('is-live'));
    const before = calls.filter((c) => c.path === '/api/day' && c.query.date === today).length;
    polls[0].fn();
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(calls.filter((c) => c.path === '/api/day' && c.query.date === today).length, before + 1);
    assert.ok(findAll(container, (n) => n.getAttribute && (n.getAttribute('class') || '').includes('ch-now')).length >= 0);
    assert.ok(text(container.querySelector('h1')).includes('Today'));
    view.destroy();
    assert.equal(timers.size, 0, 'no timer survives destroy');
    assert.equal(globalThis.document.listenerCount('kiply:changed'), 0);
    // a past day starts the timer but the tick does nothing
    timers.clear();
    const past = await mount();
    const tick = [...timers.values()].find((t) => t.ms === 15000);
    const n0 = past.calls.filter((c) => c.path === '/api/day').length;
    tick.fn();
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(past.calls.filter((c) => c.path === '/api/day').length, n0, 'a past day never polls');
    past.view.destroy();
  } finally {
    globalThis.setInterval = realSet;
    globalThis.clearInterval = realClear;
  }
});

test('render: a change announced elsewhere (an assignment in the dialog) reloads the day once', async () => {
  const { view, calls } = await mount();
  try {
    // the week tables ask for the other days of the week too, so the viewed day is counted by its date
    const viewed = () => calls.filter((c) => c.path === '/api/day' && c.query.date === DAY).length;
    const n0 = viewed();
    globalThis.document.dispatchEvent(fakeEvent('kiply:changed'));
    globalThis.document.dispatchEvent(fakeEvent('kiply:changed'));
    await new Promise((r) => setTimeout(r, 200));
    assert.equal(viewed(), n0 + 1, 'bursts are coalesced');
  } finally {
    view.destroy();
  }
});

test('render: a daemon error on first load shows a retry panel; retry succeeds without rebuilding twice', async () => {
  let fail = true;
  const { container, view } = await mount({ extraRoutes: { 'GET /api/day': () => (fail ? { __status: 502, json: { error: { code: 'x', message: 'daemon says no' } } } : fixtureDay()) } });
  try {
    assert.ok(text(container).includes('daemon says no'));
    assert.equal(container.querySelector('.tl-root').hidden, true);
    fail = false;
    buttons(container, 'Try again')[0].click();
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(container.querySelector('.tl-root').hidden, false);
    assert.equal(byClass(container, 'tl-day').length, 7);
    assert.ok(!text(container).includes('daemon says no'));
  } finally {
    view.destroy();
  }
});

test('render: fit toggle recomputes the axis and the table view toggle shows the run table', async () => {
  const { container, view } = await mount();
  try {
    const sess = view._session();
    const fitAxis = sess.axis();
    buttons(container, 'Fit to data')[0].click();
    const whole = sess.axis();
    assert.ok(whole.end - whole.start > fitAxis.end - fitAxis.start);
    assert.equal(whole.end - whole.start, 24 * 3600);
    const toggle = buttons(container, 'Table view')[0];
    toggle.click();
    assert.equal(container.querySelector('.ch-pane-table').hidden, false);
    const selectBtns = buttons(container.querySelector('.ch-pane-table'), 'Select');
    assert.ok(selectBtns.length >= 5);
    selectBtns[0].click();
    assert.deepEqual(sess.selection, { start: at('09:00'), end: at('10:00') });
    assert.equal(container.querySelector('.tl-sel').hidden, false);
  } finally {
    view.destroy();
  }
});

test('the view object follows the shell contract (id, title, dayNav, assignSelection, destroy)', () => {
  const v = T.default;
  assert.equal(v.id, 'timeline');
  assert.equal(v.title, 'Timeline');
  assert.equal(v.dayNav, true);
  for (const m of ['render', 'destroy', 'assignSelection']) assert.equal(typeof v[m], 'function');
  v.destroy(); // idempotent, even when nothing is rendered
});

// ------------------------------------------------------------------------------------------ G7: the week by work package and by app

const wpRow = (wp_id, label, seconds, pushed_s = 0) => ({ wp_id, label, seconds, pushed_s });
const WP_A = '#1234 Add CSV export to reports';
const WP_B = '#77 Other thing';

/** Four days with data in the week of DAY (all of them before any plausible "today"), one empty day in between. */
function weekFixture() {
  const mon = fixtureDay(); // 2026-11-30: 1234 for 1 h, vscode 1 h, chrome 1 h
  const tue = { date: '2026-12-01' };
  const wed = {
    ...fixtureDay(), date: '2026-12-02',
    by_wp: [wpRow(1234, WP_A, 5400, 5400), wpRow(77, WP_B, 1800, 1800)],
    by_app: [{ app: 'vscode', label: 'VS Code', seconds: 7200 }],
  };
  const thu = {
    ...fixtureDay(), date: '2026-12-03',
    by_wp: [wpRow(77, WP_B, 1200)],
    by_app: [{ app: 'chrome', label: 'Chrome', seconds: 3000 }],
  };
  const summary = [
    { date: '2026-11-30', tracked_s: 9000, assigned_s: 3600, unassigned_s: 4200, ignored_s: 0, idle_s: 1200, meeting_s: 1800, pushed_s: 0, pushable_s: 3600, is_weekend: false, dismissed: false },
    { date: tue.date, tracked_s: 0, assigned_s: 0, unassigned_s: 0, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 0, is_weekend: false, dismissed: false },
    { date: wed.date, tracked_s: 7200, assigned_s: 7200, unassigned_s: 0, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 7200, pushable_s: 0, is_weekend: false, dismissed: false },
    { date: thu.date, tracked_s: 3000, assigned_s: 1200, unassigned_s: 1800, ignored_s: 0, idle_s: 0, meeting_s: 0, pushed_s: 0, pushable_s: 1200, is_weekend: false, dismissed: false },
  ];
  return { payloads: { [DAY]: mon, [wed.date]: wed, [thu.date]: thu }, summary };
}

function weekRoutes(fx, over = {}) {
  return {
    'GET /api/day': (q) => fx.payloads[q.date] || { __status: 404, json: { error: { code: 'not_found', message: 'no such day' } } },
    'GET /api/days': () => ({ days: fx.summary }),
    ...over,
  };
}

const dayCalls = (calls) => calls.filter((c) => c.path === '/api/day').map((c) => c.query.date);
const rowsOf = (card) => findAll(card, (n) => n.tagName === 'TR').map((tr) => findAll(tr, (n) => n.tagName === 'TH' || n.tagName === 'TD').map((c) => c.textContent));
const settle = (ms = 60) => new Promise((r) => setTimeout(r, ms));
const WEEK_HEAD = ['Mon 30', 'Tue 1', 'Wed 2', 'Thu 3', 'Fri 4', 'Sat 5', 'Sun 6'];

test('weekByWp adds the by-work-package lists of the days: per day, total, pushed and not pushed', () => {
  const fx = weekFixture();
  const days = [fx.payloads[DAY], fx.payloads['2026-12-02'], fx.payloads['2026-12-03']];
  const w = T.weekByWp(days);
  assert.deepEqual(w.rows.map((r) => [r.wp_id, r.label, r.seconds, r.pushed_s, r.unpushed_s]), [[1234, WP_A, 9000, 5400, 3600], [77, WP_B, 3000, 1800, 1200]]);
  assert.deepEqual(w.rows[0].perDay, { [DAY]: 3600, '2026-12-02': 5400 });
  assert.deepEqual(w.rows[1].perDay, { '2026-12-02': 1800, '2026-12-03': 1200 });
  assert.deepEqual(w.totals, { seconds: 12000, pushed_s: 7200, unpushed_s: 4800, perDay: { [DAY]: 3600, '2026-12-02': 7200, '2026-12-03': 1200 } });
  assert.deepEqual(T.weekByWp([]).rows, []);
  assert.equal(T.weekByWp([{ date: DAY }, { date: 'x', by_wp: 'no' }, null].filter(Boolean)).totals.seconds, 0, 'junk is ignored');
});

test('weekByWp never lets rounding noise, bad numbers or an over-large pushed share show up', () => {
  const w = T.weekByWp([
    { date: DAY, by_wp: [wpRow(5, '#5 x', 0.1), wpRow(5, '#5 x', 0.2, 9), wpRow(6, '#6 y', -3), wpRow(7, '#7 z', Number.NaN), wpRow(8, null, 60, 0)] },
  ]);
  assert.deepEqual(w.rows.map((r) => [r.wp_id, r.seconds, r.pushed_s, r.unpushed_s]), [[8, 60, 0, 60], [5, 0.3, 0.2, 0.1]]);
  assert.equal(w.rows[0].label, '#8', 'a missing label falls back to the id');
  assert.equal(w.totals.seconds, 60.3);
});

test('weekByApp adds the by-app lists and orders by time, then name', () => {
  const fx = weekFixture();
  const a = T.weekByApp([fx.payloads[DAY], fx.payloads['2026-12-02'], fx.payloads['2026-12-03']]);
  assert.deepEqual(a.rows.map((r) => [r.app, r.label, r.seconds]), [['vscode', 'VS Code', 10800], ['chrome', 'Chrome', 6600]]);
  assert.deepEqual(a.rows[1].perDay, { [DAY]: 3600, '2026-12-03': 3000 });
  assert.equal(a.totals.seconds, 17400);
  assert.deepEqual(T.weekByApp([{ date: DAY, by_app: [{ app: 'b', seconds: 5 }, { app: 'a', seconds: 5 }, { app: 'z', seconds: 0 }] }]).rows.map((r) => r.app), ['a', 'b']);
});

test('weekCheck compares the table with the assigned and pushed totals of the week strip', () => {
  const fx = weekFixture();
  const days = [fx.payloads[DAY], fx.payloads['2026-12-02'], fx.payloads['2026-12-03']];
  assert.deepEqual(T.weekCheck(fx.summary, days), { ok: true, assigned_diff: 0, pushed_diff: 0 });
  const short = T.weekCheck(fx.summary, days.slice(0, 2)); // Thursday did not load: it is named in the table, the check compares what loaded
  assert.equal(short.ok, true, 'only the days that were loaded are compared');
  const moved = fx.summary.map((s) => (s.date === '2026-12-03' ? { ...s, assigned_s: 4800 } : s));
  const bad = T.weekCheck(moved, days);
  assert.equal(bad.ok, false);
  assert.equal(bad.assigned_diff, -3600);
  assert.equal(T.weekCheck(fx.summary.map((s) => ({ ...s, pushed_s: s.pushed_s + 120 })), days).ok, false, 'a pushed difference counts too');
});

test('weekRest names the tracked time that is in no work package', () => {
  const fx = weekFixture();
  assert.deepEqual(T.weekRest(fx.summary), { unassigned_s: 6000, ignored_s: 0, idle_s: 1200 });
  assert.deepEqual(T.weekRest([]), { unassigned_s: 0, ignored_s: 0, idle_s: 0 });
  assert.equal(T.weekRest([{ tracked_s: 100, assigned_s: 200, unassigned_s: 0, ignored_s: 0 }]).idle_s, 0, 'never negative');
});

test('render: the week by work package and by app are tables with the sums of the days, pushed and not pushed', async () => {
  const fx = weekFixture();
  const { container, view, calls } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    // one request per day with data: the viewed day is not asked twice, the empty day not at all, the future never
    assert.deepEqual(dayCalls(calls).sort(), [DAY, '2026-12-02', '2026-12-03']);
    const wp = byClass(container, 'tl-wk-wp')[0];
    assert.ok(wp, 'the work package table is on the page');
    assert.match(text(wp), /Work packages this week/);
    assert.match(text(wp), /Mon 30 Nov – Sun 6 Dec/);
    const rows = rowsOf(wp);
    assert.deepEqual(rows[0], ['Work package', ...WEEK_HEAD, 'Total', 'Pushed', 'Not pushed']);
    assert.deepEqual(rows[1], [WP_A, '1h 00m', '', '1h 30m', '', '', '', '', '2h 30m', '1h 30m', '1h 00m']);
    assert.deepEqual(rows[2], [WP_B, '', '', '30m', '20m', '', '', '', '50m', '30m', '20m']);
    assert.deepEqual(rows[3], ['Total', '1h 00m', '', '2h 00m', '20m', '', '', '', '3h 20m', '2h 00m', '1h 20m']);
    const apps = byClass(container, 'tl-wk-app')[0];
    assert.deepEqual(rowsOf(apps).map((r) => r[0]), ['App', 'VS Code', 'Chrome', 'Total']);
    assert.deepEqual(rowsOf(apps)[1], ['VS Code', '1h 00m', '', '2h 00m', '', '', '', '', '3h 00m']);
    assert.deepEqual(rowsOf(apps)[2], ['Chrome', '1h 00m', '', '', '50m', '', '', '', '1h 50m']);
    // what is not in the table is said, from the same totals the week strip shows
    assert.match(text(wp), /Not in the table: 1h 40m unassigned · 20m idle or locked/);
    // the table agrees with the week strip: assigned 3h 20m = 1h + 2h + 20m
    assert.equal(byClass(wp, 'tl-wk-note').filter((n) => /differ/.test(text(n))).length, 0);
    // the work package is a link to OpenProject, as in the details
    const link = findAll(wp, (n) => n.tagName === 'A' && /#1234/.test(n.textContent))[0];
    assert.equal(link.getAttribute('href'), 'https://op.example.com/work_packages/1234');
    assert.equal(link.getAttribute('rel'), 'noopener noreferrer');
  } finally {
    view.destroy();
  }
});

test('render: hostile work package and app names stay inert text in the week tables', async () => {
  const fx = weekFixture();
  const evil = '<img src=x onerror=alert(1)> \u202e#1234 javascript:alert(1)';
  fx.payloads['2026-12-02'].by_wp[0] = wpRow(1234, evil, 5400, 5400);
  fx.payloads['2026-12-02'].by_app = [{ app: 'vscode', label: '<script>x</script>', seconds: 7200 }];
  const { container, view } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    const wp = byClass(container, 'tl-wk-wp')[0];
    assert.ok(text(wp).includes('<img src=x onerror=alert(1)>'), 'shown as text');
    assert.equal(findAll(container, (n) => n.tagName === 'IMG' || n.tagName === 'SCRIPT').length, 0);
    assert.equal(findAll(wp, (n) => n.tagName === 'A').every((a) => /^https?:/.test(a.getAttribute('href'))), true);
    assert.ok(text(byClass(container, 'tl-wk-app')[0]).includes('<script>x</script>'));
  } finally {
    view.destroy();
  }
});

test('render: a day that cannot be loaded is named, the others still count, and Try again asks for it', async () => {
  const fx = weekFixture();
  let broken = true;
  const { container, view, calls } = await mount({
    extraRoutes: weekRoutes(fx, {
      'GET /api/day': (q) => (q.date === '2026-12-03' && broken ? { __status: 500, json: { error: { code: 'boom', message: 'boom' } } } : fx.payloads[q.date]),
    }),
  });
  try {
    await settle();
    const wp = byClass(container, 'tl-wk-wp')[0];
    assert.match(text(wp), /could not be loaded: Thu 3 Dec/);
    assert.deepEqual(rowsOf(wp).at(-1).slice(0, 1).concat(rowsOf(wp).at(-1).slice(-3, -2)), ['Total', '3h 00m'], 'only the days that loaded are added up');
    assert.ok(byClass(container, 'tl-wk-app')[0], 'the app table is there too');
    broken = false;
    const n = dayCalls(calls).filter((d) => d === '2026-12-03').length;
    const viewed = dayCalls(calls).filter((d) => d === DAY).length;
    buttons(wp, 'Try again')[0].click();
    await settle();
    assert.equal(dayCalls(calls).filter((d) => d === '2026-12-03').length, n + 1);
    assert.equal(dayCalls(calls).filter((d) => d === DAY).length, viewed, 'the viewed day is already on the screen: it is not asked for again');
    assert.doesNotMatch(text(byClass(container, 'tl-wk-wp')[0]), /could not be loaded/);
    assert.deepEqual(rowsOf(byClass(container, 'tl-wk-wp')[0]).at(-1).slice(-3), ['3h 20m', '2h 00m', '1h 20m']);
  } finally {
    view.destroy();
  }
});

test('render: a table that disagrees with the week strip says so instead of looking right', async () => {
  const fx = weekFixture();
  fx.summary = fx.summary.map((s) => (s.date === '2026-12-03' ? { ...s, assigned_s: 4800, unassigned_s: 0 } : s));
  const { container, view } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    assert.match(text(byClass(container, 'tl-wk-wp')[0]), /differs from the week strip by 1h 00m/);
  } finally {
    view.destroy();
  }
});

test('render: the other days are asked again only when they changed, when the user changed something, or when they are stale', async () => {
  const fx = weekFixture();
  const { container, view, calls } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    const sess = view._session();
    const count = (d) => dayCalls(calls).filter((x) => x === d).length;
    assert.equal(count('2026-12-02'), 1);
    await sess.load({ quiet: true });
    await settle();
    assert.equal(count('2026-12-02'), 1, 'nothing changed in the week strip: no new request for the other days');
    assert.equal(count(DAY), 2, 'the viewed day is always reloaded');
    // the week strip says Wednesday changed
    fx.summary = fx.summary.map((s) => (s.date === '2026-12-02' ? { ...s, assigned_s: 7000, unassigned_s: 200, pushed_s: 7000 } : s));
    fx.payloads['2026-12-02'] = { ...fx.payloads['2026-12-02'], by_wp: [wpRow(1234, WP_A, 5200, 5200), wpRow(77, WP_B, 1800, 1800)] };
    await sess.load({ quiet: true });
    await settle();
    assert.equal(count('2026-12-02'), 2);
    assert.equal(count('2026-12-03'), 1, 'Thursday did not change');
    assert.equal(rowsOf(byClass(container, 'tl-wk-wp')[0])[1][3], '1h 27m', 'the new number is on the screen');
    // an assignment made in the dialog clears everything
    globalThis.document.dispatchEvent(fakeEvent('kiply:changed'));
    await settle(250);
    assert.equal(count('2026-12-02'), 3);
    assert.equal(count('2026-12-03'), 2);
  } finally {
    view.destroy();
  }
});

test('render: dismissed days are included in the week table and the note says they are left out of Push', async () => {
  const fx = weekFixture();
  fx.summary = fx.summary.map((s) => (s.date === '2026-12-02' ? { ...s, dismissed: true } : s));
  const { container, view } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    const wp = byClass(container, 'tl-wk-wp')[0];
    assert.match(text(wp), /Dismissed days are included here but left out of Push: Wed 2 Dec\./);
    assert.equal(rowsOf(wp).at(-1).at(-3), '3h 20m', 'the dismissed day still counts, as in the day panel');
  } finally {
    view.destroy();
  }
  const clean = await mount({ extraRoutes: weekRoutes(weekFixture()) });
  try {
    await settle();
    assert.doesNotMatch(text(byClass(clean.container, 'tl-wk-wp')[0]), /Dismissed days/);
  } finally {
    clean.view.destroy();
  }
});

test('render: moving to another week asks for that week and never shows the old one', async () => {
  const fx = weekFixture();
  const { container, view, calls } = await mount({ extraRoutes: weekRoutes(fx) });
  try {
    await settle();
    UI.state.day = '2026-12-02';
    const sess = view._session();
    sess.day = '2026-11-23'; // the previous week: nothing there
    fx.summary = [{ date: '2026-11-23', tracked_s: 0, assigned_s: 0, unassigned_s: 0, ignored_s: 0, idle_s: 0, pushed_s: 0 }];
    fx.payloads['2026-11-23'] = { ...fixtureDay(), date: '2026-11-23', by_wp: [], by_app: [], totals: {} };
    await sess.load({ quiet: true });
    await settle();
    const wp = byClass(container, 'tl-wk-wp')[0];
    assert.match(text(wp), /Mon 23 Nov – Sun 29 Nov/);
    assert.match(text(wp), /Nothing is assigned to a work package this week/);
    assert.equal(findAll(wp, (n) => n.tagName === 'TABLE').length, 0);
    assert.ok(!text(wp).includes(WP_A));
  } finally {
    view.destroy();
  }
});

// ------------------------------------------------------------------------------------------ G7: Never record this

const SETTINGS = () => ({
  ui: { week_starts_monday: true },
  tracking: { ignore_apps: ['bitwarden', 'keepassxc'], ignore_domains: ['accounts.google.com', 'bitwarden.com'], no_title_apps: ['outlook'] },
});
const DRY_RUN = { dry_run: true, mode: 'text', counts: { segments: 7, meetings: 0, window_spans: 4, tab_spans: 3, evidence: 1, cache: 2 }, deleted: 10, neutralised: 7, neutralised_s: 3600, wal_truncated: null, matched_not_removed: { rules: [4], manual_assignments: 2, pushes: 0 } };
const REAL_RUN = { ...DRY_RUN, dry_run: false, wal_truncated: true };
const bodyText = (args) => (typeof args.body === 'string' ? args.body : args.body.textContent);
const scrubCalls = (calls) => calls.filter((c) => c.path === '/api/maintenance/scrub').map((c) => c.body);
const putCalls = (calls) => calls.filter((c) => c.method === 'PUT' && c.path === '/api/settings').map((c) => c.body);

/** A mount whose daemon keeps its settings: PUT replaces the leaves it is given, as the real one does. */
async function mountNever({ settings = SETTINGS(), dry = DRY_RUN, real = REAL_RUN, putError = null, dayPayload } = {}) {
  const current = settings;
  const ctx = await mount({
    dayPayload,
    extraRoutes: {
      'GET /api/settings': () => current,
      'PUT /api/settings': (q, body) => {
        if (putError) return putError;
        Object.assign(current.tracking, body.tracking);
        return { ...current, restart_required: false };
      },
      'POST /api/maintenance/scrub': (q, body) => {
        if (body.dry_run === true) return dry && dry.__status ? dry : dry;
        return real;
      },
    },
  });
  ctx.current = current;
  ctx.begin = ctx.calls.length; // everything the user's click causes comes after this
  ctx.after = () => ctx.calls.slice(ctx.begin);
  return ctx;
}

function showDetails(view, container, sliceObj) {
  const sess = view._session();
  sess.detailInfo = { slice: sliceObj, meeting: null, gap: null, evidence: [] };
  sess.renderDetails();
  return container.querySelector('.tl-details');
}

test('normalizeDomain reads a domain entry as the daemon does', () => {
  assert.equal(T.normalizeDomain('  GitHub.COM. '), 'github.com');
  assert.equal(T.normalizeDomain('*.example.org'), 'example.org');
  assert.equal(T.normalizeDomain('.example.org'), 'example.org');
  assert.equal(T.normalizeDomain(null), '');
  assert.equal(T.normalizeDomain('a'.repeat(300)).length, 253);
});

test('domainTarget accepts a plain host name with a dot and nothing else', () => {
  assert.deepEqual(T.domainTarget('GitHub.com'), { kind: 'domain', value: 'github.com', label: 'github.com', key: 'ignore_domains', warn: '' });
  assert.equal(T.domainTarget('xn--bcher-kva.example').value, 'xn--bcher-kva.example');
  assert.equal(T.domainTarget('192.168.0.10').value, '192.168.0.10');
  assert.equal(T.domainTarget(' a.com\n').value, 'a.com', 'surrounding blanks are trimmed, as the daemon does');
  for (const bad of ['localhost', 'com', 'a_b.com', 'exa mple.com', '', null, undefined, '-a.com', 'a-.com', 'a..com', `${'x'.repeat(64)}.com`, 'a.com/path', 'a.com:8080', 'http://a.com', 'bücher.example', 'a.com\u202e', 'a\u0000.com']) {
    assert.equal(T.domainTarget(bad), null, JSON.stringify(bad));
  }
});

test('appTarget writes the class in lower case and refuses what would match unrelated apps or hides text', () => {
  assert.deepEqual(T.appTarget('Google-Chrome', 'Chrome', 'chrome'), { kind: 'app', value: 'google-chrome', label: 'Chrome', key: 'ignore_apps', warn: 'browser' });
  assert.equal(T.appTarget('Slack', 'Slack', 'slack').warn, 'app');
  assert.equal(T.appTarget('st'), null, 'two characters match far too much');
  assert.equal(T.appTarget('abc').value, 'abc');
  assert.equal(T.appTarget('x'.repeat(101)), null);
  assert.equal(T.appTarget('evil\u202eclass'), null, 'a bidi override never goes into a list');
  assert.equal(T.appTarget('a\u0000bc'), null);
  assert.equal(T.appTarget(null), null);
});

test('neverRecordTarget: a site by its domain, an app by its class, nothing for what has nothing to stop', () => {
  const site = slice('10:00', '11:00', { app: 'chrome', label: 'Chrome · github.com', ctx_key: 'chrome|domain=github.com', facets: { app: 'chrome', domain: 'github.com', wm_class: 'google-chrome' } });
  assert.equal(T.neverRecordTarget(site).value, 'github.com', 'the site, not the whole browser');
  const app = slice('10:00', '11:00', { app: 'slack', label: 'Slack', ctx_key: 'slack|wm=Slack', facets: { app: 'slack', wm_class: 'Slack', app_id: 'com.slack.Slack' } });
  assert.deepEqual([T.neverRecordTarget(app).kind, T.neverRecordTarget(app).value], ['app', 'slack']);
  const byId = slice('10:00', '11:00', { app: 'slack', facets: { app: 'slack', app_id: 'com.Slack.Slack' } });
  assert.equal(T.neverRecordTarget(byId).value, 'com.slack.slack', 'the app id when there is no class');
  const unmatched = slice('10:00', '11:00', { app: 'chrome', label: 'Chrome (unmatched)', ctx_key: 'chrome|unmatched', facets: { app: 'chrome', wm_class: 'google-chrome' } });
  assert.equal(T.neverRecordTarget(unmatched).warn, 'browser');
  // a domain that cannot be written exactly never turns into "the whole browser"
  const local = slice('10:00', '11:00', { app: 'chrome', facets: { app: 'chrome', domain: 'localhost', wm_class: 'google-chrome' } });
  assert.equal(T.neverRecordTarget(local), null);
  const short = slice('10:00', '11:00', { app: 'terminal', facets: { app: 'terminal', wm_class: 'st' } });
  assert.equal(T.neverRecordTarget(short), null);
  assert.equal(T.neverRecordTarget(slice('10:00', '11:00', { facets: { app: 'vscode', project: 'atlas' } })), null, 'no class, no domain: nothing to write');
  for (const nothing of [
    { kind: 'idle', app: 'idle', facets: { app: 'idle', wm_class: 'whatever' } },
    { kind: 'locked', app: 'locked', facets: { app: 'locked', wm_class: 'whatever' } },
    { app: 'private', facets: { app: 'private' } },
    { ctx_key: 'kiply', facets: { app: 'kiply', wm_class: 'google-chrome', domain: 'localhost.example' } },
    { track: 'meeting', app: 'meeting', facets: { app: 'meeting', wm_class: 'teams-for-linux' } },
  ]) {
    assert.equal(T.neverRecordTarget(slice('10:00', '11:00', nothing)), null, JSON.stringify(nothing));
  }
  assert.equal(T.neverRecordTarget(null), null);
});

test('planIgnoreEntry adds to the list the daemon has, never duplicates, never replaces', () => {
  const dom = T.domainTarget('github.com');
  const plan = T.planIgnoreEntry(['accounts.google.com', 'bitwarden.com'], dom);
  assert.deepEqual(plan, { add: true, coveredBy: null, next: ['accounts.google.com', 'bitwarden.com', 'github.com'] });
  assert.deepEqual(T.planIgnoreEntry(['GitHub.com.'], dom), { add: false, coveredBy: 'github.com', next: ['GitHub.com.'] }, 'the same domain written another way');
  assert.equal(T.planIgnoreEntry(['*.github.com'], T.domainTarget('gist.github.com')).coveredBy, 'github.com', 'a parent domain covers its subdomains');
  assert.equal(T.planIgnoreEntry(['hub.com'], dom).add, true, 'a suffix that is not on a label boundary does not cover it');
  const app = T.appTarget('google-chrome', 'Chrome', 'chrome');
  assert.equal(T.planIgnoreEntry(['chrome'], app).coveredBy, 'chrome', 'an entry that is part of the class matches it already');
  assert.equal(T.planIgnoreEntry([' '], app).add, true, 'a blank entry covers nothing');
  assert.deepEqual(T.planIgnoreEntry([], app).next, ['google-chrome']);
  // the list was not read: writing only the new entry would drop the defaults
  for (const bad of [undefined, null, 'x', {}, [1], ['a', null]]) assert.throws(() => T.planIgnoreEntry(bad, dom), /could not be read/);
  assert.throws(() => T.planIgnoreEntry(Array.from({ length: 500 }, (_, i) => `d${i}.example`), dom), /most the daemon accepts/);
});

test('scrubSummary reads the daemon answer and is forgiving about what is missing', () => {
  assert.deepEqual(T.scrubSummary(DRY_RUN), { neutralised: 7, neutralised_s: 3600, deleted: 10, screenshots: 0, proposals: 0, undo: 0, rules: 1, manual: 2, pushes: 0, walPending: false, total: 17 });
  assert.equal(T.scrubSummary({ ...REAL_RUN, wal_truncated: false }).walPending, true);
  assert.deepEqual(T.scrubSummary(null), { neutralised: 0, neutralised_s: 0, deleted: 0, screenshots: 0, proposals: 0, undo: 0, rules: 0, manual: 0, pushes: 0, walPending: false, total: 0 });
  const copies = T.scrubSummary({ ...DRY_RUN, counts: { ...DRY_RUN.counts, screenshots: 2, proposals: 3, undo_log: 1 }, deleted: 16 });
  assert.deepEqual([copies.screenshots, copies.proposals, copies.undo, copies.deleted], [2, 3, 1, 16]);
  assert.equal(T.scrubSummary({ neutralised: -4, deleted: 'x' }).total, 0);
});

test('render: the details of a site offer Never record, and idle, private, meeting and own-UI time do not', async () => {
  const { container, view } = await mount();
  try {
    const day = fixtureDay();
    const det = showDetails(view, container, day.slices[2]); // chrome · github.com
    assert.equal(buttons(det, 'Never record this').length, 1);
    assert.equal(buttons(det, 'Assign this block').length, 1, 'next to the assignment action');
    for (const i of [1, 3, 4]) assert.equal(buttons(showDetails(view, container, day.slices[i]), 'Never record this').length, 0, `slice ${i}`);
    const pushed = { ...day.slices[2], pushed: true, assignment: { ...RULE, push_id: 5, source: 'push' } };
    const det2 = showDetails(view, container, pushed);
    assert.equal(buttons(det2, 'Never record this').length, 1, 'pushed time can still be stopped going forward');
    assert.equal(buttons(det2, 'Assign this block').length, 0, 'but it cannot be re-assigned');
    const priv = slice('13:00', '13:10', { app: 'private', label: 'Private', ctx_key: 'private', facets: { app: 'private' } });
    assert.equal(buttons(showDetails(view, container, priv), 'Never record this').length, 0);
  } finally {
    view.destroy();
  }
});

test('render: Never record this on a site asks first, adds the domain to the daemon list, then offers the scrub with a dry run first', async () => {
  const { container, view, calls, captured, after } = await mountNever();
  try {
    const day = fixtureDay();
    buttons(showDetails(view, container, day.slices[2]), 'Never record this')[0].click();
    await settle();
    // 1. the first confirmation says what exactly is written, and nothing was sent before it
    assert.equal(captured.confirms[0].title, 'Never record this site?');
    assert.equal(captured.confirms[0].danger, undefined, 'a setting that can be undone is not a danger button');
    assert.match(bodyText(captured.confirms[0]), /github\.com and its subdomains is recorded as private time/);
    assert.match(bodyText(captured.confirms[0]), /Ignore domains/);
    // 2. read, add, write: the defaults stay
    const seq = after().map((c) => `${c.method} ${c.path}${c.body && c.body.dry_run ? ' dry' : c.body && c.body.confirm ? ' confirm' : ''}`);
    assert.deepEqual(seq, ['GET /api/settings', 'PUT /api/settings', 'POST /api/maintenance/scrub dry', 'POST /api/maintenance/scrub confirm']);
    assert.deepEqual(putCalls(calls), [{ tracking: { ignore_domains: ['accounts.google.com', 'bitwarden.com', 'github.com'] } }]);
    // 3. the scrub: dry run, then an explicit second confirmation, then the real thing (text mode keeps the time)
    assert.deepEqual(scrubCalls(calls), [{ match: 'github.com', mode: 'text', dry_run: true }, { match: 'github.com', mode: 'text', confirm: true }]);
    const second = captured.confirms[1];
    assert.equal(second.title, 'Also remove what is already stored?');
    assert.equal(second.danger, true);
    assert.equal(second.cancelLabel, 'Keep stored data');
    assert.match(bodyText(second), /7 recorded rows \(1h 00m\) would become private time: the time stays/);
    assert.match(bodyText(second), /10 window, tab, commit or cache records would be deleted/);
    assert.match(bodyText(second), /1 rule, 2 manual assignments also contain the text\. Those are never changed\./);
    assert.match(bodyText(second), /Hours that a rule assigned to a work package and that are not pushed yet lose that assignment/);
    assert.match(bodyText(second), /Manual assignments and pushed time are not affected/);
    assert.match(bodyText(second), /It cannot be undone/);
    // 4. what the user is told comes from the real answer
    const toasts = captured.toasts.map((t) => t[0]);
    assert.ok(toasts.includes('github.com is not recorded from now on.'));
    assert.match(toasts.at(-1), /7 recorded rows \(1h 00m\) turned into private time, 10 other records deleted/);
    assert.ok(captured.announce >= 2, 'the day reloads after the setting and after the scrub');
  } finally {
    view.destroy();
  }
});

test('render: the scrub dialog and its toast name the screenshots, proposals and undo records it deletes', async () => {
  const counts = { ...DRY_RUN.counts, screenshots: 2, proposals: 3, undo_log: 1 };
  const dry = { ...DRY_RUN, counts, deleted: 16 };
  const { container, view, captured } = await mountNever({ dry, real: { ...dry, dry_run: false, wal_truncated: true } });
  try {
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    const body = bodyText(captured.confirms[1]);
    assert.match(body, /10 window, tab, commit or cache records would be deleted/);
    assert.match(body, /2 screenshots taken while it was on screen would be deleted/);
    assert.match(body, /3 proposals from Claude would be deleted/);
    assert.match(body, /The Undo record of 1 recently created rule would be deleted/);
    assert.match(captured.toasts.map((t) => t[0]).at(-1), /14 other records deleted, 2 screenshots deleted/);
  } finally {
    view.destroy();
  }
});

test('render: cancelling the first confirmation changes and sends nothing at all', async () => {
  const { container, view, captured, after } = await mountNever();
  try {
    T.deps.confirmDialog = async (args) => { captured.confirms.push(args); return false; };
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.equal(captured.confirms.length, 1);
    assert.deepEqual(after(), []);
    assert.equal(captured.announce, 0);
  } finally {
    view.destroy();
  }
});

test('render: keeping the stored data leaves the setting saved and only ever runs the dry run', async () => {
  const { container, view, calls, captured } = await mountNever();
  try {
    T.deps.confirmDialog = async (args) => { captured.confirms.push(args); return captured.confirms.length < 2; };
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.equal(captured.confirms.length, 2);
    assert.equal(putCalls(calls).length, 1, 'the setting was saved');
    assert.deepEqual(scrubCalls(calls), [{ match: 'github.com', mode: 'text', dry_run: true }], 'nothing was scrubbed');
  } finally {
    view.destroy();
  }
});

test('render: nothing stored that matches means no second dialog and no real scrub', async () => {
  const none = { ...DRY_RUN, counts: {}, deleted: 0, neutralised: 0, neutralised_s: 0, matched_not_removed: { rules: [], manual_assignments: 0, pushes: 0 } };
  const { container, view, calls, captured } = await mountNever({ dry: none });
  try {
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.equal(captured.confirms.length, 1);
    assert.equal(scrubCalls(calls).length, 1);
    assert.match(captured.toasts.at(-1)[0], /Nothing that is already stored contains it/);
  } finally {
    view.destroy();
  }
});

test('render: a domain the list already covers is not added twice, and the stored data is still offered', async () => {
  const settings = SETTINGS();
  settings.tracking.ignore_domains.push('GitHub.com');
  const { container, view, calls, captured } = await mountNever({ settings });
  try {
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.deepEqual(putCalls(calls), []);
    assert.ok(captured.toasts.some(([m]) => /already covered by the entry "github\.com"/.test(m)));
    assert.equal(scrubCalls(calls).length, 2, 'older data may still be stored');
  } finally {
    view.destroy();
  }
});

test('render: a refused save stops there: no scrub, no reload, the daemon message shown', async () => {
  const { container, view, calls, captured } = await mountNever({ putError: { __status: 400, json: { error: { code: 'bad_settings', message: 'tracking.ignore_domains: too many entries' } } } });
  try {
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.deepEqual(scrubCalls(calls), []);
    assert.equal(captured.announce, 0);
    assert.equal(captured.toasts.at(-1)[1].kind, 'error');
    assert.match(captured.toasts.at(-1)[0], /Could not change the setting: tracking\.ignore_domains: too many entries/);
  } finally {
    view.destroy();
  }
});

test('render: settings the daemon did not describe are never overwritten with just the new entry', async () => {
  const { container, view, calls, captured } = await mountNever({ settings: { ui: { week_starts_monday: true } } });
  try {
    buttons(showDetails(view, container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.deepEqual(putCalls(calls), [], 'a PUT of one entry would have replaced bitwarden.com and the other defaults');
    assert.deepEqual(scrubCalls(calls), []);
    assert.match(captured.toasts.at(-1)[0], /current list could not be read/);
  } finally {
    view.destroy();
  }
});

test('render: a failing dry run or scrub is reported and never retried blindly', async () => {
  const boom = { __status: 500, json: { error: { code: 'boom', message: 'database is locked' } } };
  const a = await mountNever({ dry: boom });
  try {
    buttons(showDetails(a.view, a.container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.equal(putCalls(a.calls).length, 1, 'the setting stays saved');
    assert.deepEqual(scrubCalls(a.calls), [{ match: 'github.com', mode: 'text', dry_run: true }]);
    assert.match(a.captured.toasts.at(-1)[0], /Could not check the stored data: database is locked/);
  } finally {
    a.view.destroy();
  }
  const b = await mountNever({ real: boom });
  try {
    buttons(showDetails(b.view, b.container, fixtureDay().slices[2]), 'Never record this')[0].click();
    await settle();
    assert.equal(scrubCalls(b.calls).length, 2);
    assert.match(b.captured.toasts.at(-1)[0], /Could not remove the stored data: database is locked/);
    assert.equal(b.captured.toasts.at(-1)[1].kind, 'error');
  } finally {
    b.view.destroy();
  }
});

test('render: Never record this on an app writes ignore_apps, warns about the whole application and keeps hostile text inert', async () => {
  const day = fixtureDay();
  const hostile = '<img src=x onerror=alert(1)>';
  const app = slice('13:00', '13:30', { app: 'slack', label: 'Slack', ctx_key: 'slack|wm=Slack', facets: { app: 'slack', wm_class: 'Slack' } });
  const odd = slice('13:30', '14:00', { app: 'other', label: 'Odd', ctx_key: `other|wm=${hostile}`, facets: { app: 'other', wm_class: hostile } });
  day.slices.push(app, odd);
  const { container, view, calls, captured } = await mountNever({ dayPayload: day });
  try {
    buttons(showDetails(view, container, app), 'Never record this')[0].click();
    await settle();
    assert.equal(captured.confirms[0].title, 'Never record this app?');
    assert.match(bodyText(captured.confirms[0]), /every window whose application name contains slack is recorded as private time/);
    assert.match(bodyText(captured.confirms[0]), /every window of the application, not only the one on screen/);
    assert.deepEqual(putCalls(calls), [{ tracking: { ignore_apps: ['bitwarden', 'keepassxc', 'slack'] } }]);
    assert.equal(scrubCalls(calls)[0].match, 'slack');
    // a class made of markup is written as text and shown as text
    captured.confirms.length = 0;
    buttons(showDetails(view, container, odd), 'Never record this')[0].click();
    await settle();
    assert.ok(bodyText(captured.confirms[0]).includes(hostile));
    assert.equal(findAll(captured.confirms[0].body, (n) => n.tagName === 'IMG').length, 0);
    assert.deepEqual(putCalls(calls).at(-1), { tracking: { ignore_apps: ['bitwarden', 'keepassxc', 'slack', hostile] } });
  } finally {
    view.destroy();
  }
});

test('render: a browser that cannot be told apart by site warns that every site would become private', async () => {
  const day = fixtureDay();
  const unmatched = slice('13:00', '13:30', { app: 'chrome', label: 'Chrome (unmatched)', ctx_key: 'chrome|unmatched', facets: { app: 'chrome', wm_class: 'google-chrome' } });
  day.slices.push(unmatched);
  const { container, view, captured } = await mountNever({ dayPayload: day });
  try {
    buttons(showDetails(view, container, unmatched), 'Never record this')[0].click();
    await settle();
    assert.match(bodyText(captured.confirms[0]), /every site opened in it becomes private time/);
  } finally {
    view.destroy();
  }
});

test('render: a site in the Browser sites list can be stopped from there, through the same confirmation', async () => {
  const { container, view, calls, captured } = await mountNever();
  try {
    const btn = findAll(container, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Never record github.com')[0];
    assert.ok(btn, 'one button per domain of the list');
    btn.click();
    await settle();
    assert.equal(captured.confirms[0].title, 'Never record this site?');
    assert.deepEqual(putCalls(calls), [{ tracking: { ignore_domains: ['accounts.google.com', 'bitwarden.com', 'github.com'] } }]);
  } finally {
    view.destroy();
  }
});

test('render: a domain that cannot be written exactly says so instead of opening the dialog', async () => {
  const { view, calls, captured } = await mountNever();
  try {
    const r = await view._session().neverRecord(T.domainTarget('localhost'));
    assert.equal(r.changed, false);
    assert.equal(captured.confirms.length, 0);
    assert.match(captured.toasts.at(-1)[0], /Settings → Tracking/);
    assert.deepEqual(putCalls(calls), []);
  } finally {
    view.destroy();
  }
});

// ------------------------------------------------------------------------------------------ zoom and the activities of a range

const GITHUB_TREE = (extra = {}) => ({
  groups: [
    {
      app: 'chrome', label: 'Chrome', seconds: 3600,
      nodes: [{
        id: 'chrome|domain=github.com', level: 'context', label: 'github.com', ctx_key: 'chrome|domain=github.com', seconds: 3600, assigned_s: 0, unassigned_s: 3600, ignored_s: 0,
        clause: { app: 'chrome', domain: 'github.com' }, assignment: null,
        children: [
          { id: 'url=github.com/AcmeLabs/web-portal', level: 'detail', label: 'AcmeLabs/web-portal', seconds: 1800, assigned_s: 0, unassigned_s: 1800, ignored_s: 0, clause: { app: 'chrome', domain: 'github.com', url: { op: 'prefix', value: 'github.com/AcmeLabs/web-portal' } }, assignment: null, children: [] },
          { id: 'url=github.com', level: 'detail', label: '/', seconds: 1200, assigned_s: 0, unassigned_s: 1200, ignored_s: 0, clause: { app: 'chrome', domain: 'github.com', url: { op: 'equals', value: 'github.com' } }, assignment: null, children: [] },
          { id: 'x > (everything else)', level: 'detail', label: 'Everything else', residual: true, seconds: 600, assigned_s: 0, unassigned_s: 600, ignored_s: 0, clause: { app: 'chrome', domain: 'github.com' }, assignment: null, children: [] },
        ],
      }],
    },
  ],
  ...extra,
});
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const byLabel = (root, label) => findAll(root, (n) => n.getAttribute && n.getAttribute('aria-label') === label)[0];

test('render: selecting a range lists its activities (app, context and the pages inside it), cut to that time', async () => {
  const asked = [];
  const { container, view } = await mount({
    extraRoutes: { 'GET /api/activities': (q) => { asked.push(q); return q.start ? GITHUB_TREE() : { groups: [] }; } },
  });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    const panel = container.querySelector('.tl-sel');
    assert.match(text(panel), /Chrome · github.com/, 'the main contexts show straight away, from the day on screen');
    assert.equal(byClass(panel, 'tl-act').length, 0, 'the full list is not there yet');
    await sleep(260);
    const act = byClass(panel, 'tl-act')[0];
    assert.ok(act, 'the activities of the range arrived');
    const rangeCall = asked.find((q) => q.start);
    assert.deepEqual([rangeCall.from, rangeCall.to, Number(rangeCall.start), Number(rangeCall.end)], [DAY, DAY, at('10:20'), at('11:20')]);
    const t = text(act);
    for (const part of ['Activities in this range', 'Chrome', 'github.com', 'AcmeLabs/web-portal', '/', 'Everything else', '30m', '1h 00m', 'Unassigned']) assert.ok(t.includes(part), `${part} in ${t}`);
    assert.equal(byClass(panel, 'tl-ctx').length, 0, 'the short list is replaced, not shown twice');
    assert.equal(findAll(act, (n) => n.tagName === 'DETAILS').length, 0, 'no bare <details> markers');
    const twist = findAll(act, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Collapse github.com')[0];
    assert.ok(twist, 'a short tree is open (nothing to click to see the repositories) and says so with a chevron button');
    assert.equal(twist.getAttribute('aria-expanded'), 'true');
    assert.ok(findAll(act, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === 'Select AcmeLabs/web-portal').length === 1, 'every row can be ticked');
    assert.ok(buttons(panel, 'Assign to work package').length === 1, 'the actions stay');
  } finally {
    view.destroy();
  }
});

const tickBox = (box, on = true) => { box.checked = on; box.dispatchEvent(new globalThis.Event('change')); };
const ariaBox = (root, label) => findAll(root, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === label)[0];

test('render: ticking activities of the range, Assign hands only those clauses and the selected window to the dialog', async () => {
  const { container, view, captured } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    assert.equal(byClass(panel, 'tl-sel-ticks')[0].hidden, true, 'nothing ticked: no selection line');
    tickBox(ariaBox(panel, 'Select AcmeLabs/web-portal'));
    tickBox(ariaBox(panel, 'Select /'));
    const info = byClass(panel, 'tl-sel-ticks')[0];
    assert.equal(info.hidden, false);
    assert.match(text(info), /2 selected · 50m \(50m unassigned\)/);
    assert.match(text(info), /apply to the ticked activities only/);
    buttons(panel, 'Assign to work package')[0].click();
    await sleep(20);
    const args = captured.assign.at(-1);
    assert.equal(args.ranges, null, 'not the whole range: the daemon cuts the clauses to the window');
    assert.deepEqual(args.window, { start: at('10:20'), end: at('11:20') });
    assert.deepEqual(args.clauses.map((c) => [c.label, c.clause.url.value, c.seconds, c.checked]), [['AcmeLabs/web-portal', 'github.com/AcmeLabs/web-portal', 1800, true], ['/', 'github.com', 1200, true]]);
    assert.deepEqual(args.scope, { from: DAY, to: DAY });
    assert.equal(args.seconds, 3000);
    assert.match(args.label, /10:20–11:20 · 2 activities/);
    assert.equal(args.defaults.persist, true);
    // the range stays so the user can go on ticking and assigning; what was ticked is assigned now, so its ticks are gone
    assert.deepEqual(sess.selection, { start: at('10:20'), end: at('11:20') }, 'the dialog changed something: the range is kept');
    await sleep(40);
    assert.equal(sess.ticked(), null, 'the assigned rows are no longer ticked');
    assert.equal(byClass(container.querySelector('.tl-sel'), 'tl-sel-ticks')[0].hidden, true);
    tickBox(ariaBox(container.querySelector('.tl-sel'), 'Select AcmeLabs/web-portal'));
    buttons(container.querySelector('.tl-sel'), 'Assign to work package')[0].click();
    await sleep(20);
    assert.equal(captured.assign.length >= 2, true, 'and it can assign again from the same range');
  } finally {
    view.destroy();
  }
});

test('render: Ignore with ticks sends the ticked clauses in ignore mode; the context box replaces its pages', async () => {
  const { container, view, captured } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    tickBox(ariaBox(panel, 'Select AcmeLabs/web-portal'));
    tickBox(ariaBox(panel, 'Select github.com'));
    buttons(panel, 'Ignore as not work')[0].click();
    await sleep(20);
    const args = captured.assign.at(-1);
    assert.equal(args.defaults.action, 'ignore');
    assert.deepEqual(args.clauses.map((c) => c.label), ['github.com'], 'the context already covers the page');
    assert.ok(args.window);
  } finally {
    view.destroy();
  }
});

test('render: with nothing ticked Assign still assigns the whole selection, as before', async () => {
  const { container, view, captured } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('09:30'), end: at('11:40') });
    await sleep(260);
    buttons(container.querySelector('.tl-sel'), 'Assign to work package')[0].click();
    await sleep(20);
    const args = captured.assign.at(-1);
    assert.ok(Array.isArray(args.ranges) && args.ranges.length > 0, 'exact ranges of the selection');
    assert.equal('window' in args, false);
  } finally {
    view.destroy();
  }
});

test('render: ticks survive the 15 s refresh and an identical answer, and Clear ticks / a new range / clearing the selection drop them', async () => {
  const { container, view, calls } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    tickBox(ariaBox(container.querySelector('.tl-sel'), 'Select example.com') || ariaBox(container.querySelector('.tl-sel'), 'Select github.com'));
    assert.equal(sess.ticked().descriptors.length, 1);
    const tree = byClass(container.querySelector('.tl-sel'), 'tl-act')[0];
    sess.renderSelection(); // what every refresh does
    await sleep(260); // ...and it asks again; the answer is the same
    assert.equal(sess.ticked().descriptors.length, 1, 'still ticked');
    assert.equal(ariaBox(container.querySelector('.tl-sel'), 'Select github.com').checked, true, 'and drawn ticked');
    assert.ok(tree, 'the tree was there all along');
    assert.match(text(container.querySelector('.tl-sel-ticks')), /1 selected/);
    buttons(container.querySelector('.tl-sel'), 'Clear ticks')[0].click();
    assert.equal(sess.ticked(), null);
    assert.equal(container.querySelector('.tl-sel-ticks').hidden, true);
    tickBox(ariaBox(container.querySelector('.tl-sel'), 'Select github.com'));
    sess.setSelection({ start: at('10:20'), end: at('11:30') }); // another range
    assert.equal(sess.ticked(), null, 'the old ticks belong to the old range');
    await sleep(260);
    assert.equal(ariaBox(container.querySelector('.tl-sel'), 'Select github.com').checked, false);
    tickBox(ariaBox(container.querySelector('.tl-sel'), 'Select github.com'));
    sess.setSelection(null);
    sess.setSelection({ start: at('10:20'), end: at('11:30') });
    assert.equal(sess.ticked(), null, 'a cleared selection starts again');
    assert.ok(calls.filter((c) => c.path === '/api/activities' && c.query && c.query.start).length >= 3);
  } finally {
    view.destroy();
  }
});

test('render: the key assigns what is ticked, and ticks of a range that is still loading are never used', async () => {
  const { container, view, captured } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    tickBox(ariaBox(container.querySelector('.tl-sel'), 'Select github.com'));
    sess.setSelection({ start: at('10:25'), end: at('11:20') }); // the new range's tree has not arrived
    await view.assignSelection();
    const args = captured.assign.at(-1);
    assert.ok(Array.isArray(args.ranges), 'the old ticks are not applied to the new range');
    assert.equal('window' in args, false);
  } finally {
    view.destroy();
  }
});

test('render: several quick selections ask once, and an answer for an older selection is dropped', async () => {
  const asked = [];
  let release;
  const slow = new Promise((r) => { release = r; });
  const { container, view } = await mount({
    extraRoutes: {
      'GET /api/activities': async (q) => {
        if (!q.start) return { groups: [] };
        asked.push(q);
        if (Number(q.start) === at('09:00')) await slow; // the first selection answers last
        return GITHUB_TREE({ marker: String(q.start) });
      },
    },
  });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('09:00'), end: at('09:30') });
    sess.setSelection({ start: at('09:00'), end: at('09:40') });
    sess.setSelection({ start: at('09:00'), end: at('09:50') });
    await sleep(260);
    assert.equal(asked.length, 1, 'the settled selection is the only one asked for');
    assert.equal(Number(asked[0].end), at('09:50'));
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    release();
    await sleep(20);
    const panel = container.querySelector('.tl-sel');
    assert.match(text(panel), /10:20–11:20/);
    assert.equal(byClass(panel, 'tl-act').length, 1);
  } finally {
    view.destroy();
  }
});

test('render: when the activities of a range cannot be loaded the main contexts stay and the panel says so', async () => {
  const { container, view } = await mount({
    extraRoutes: { 'GET /api/activities': (q) => (q.start ? { __status: 500, json: { error: { code: 'server_error', message: 'boom', details: {} } } } : { groups: [] }) },
  });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    assert.match(text(panel), /Chrome · github.com/);
    assert.match(text(panel), /could not be loaded, so only its main contexts are listed/);
    assert.equal(byClass(panel, 'tl-act').length, 0);
  } finally {
    view.destroy();
  }
});

test('render: the activities of the range survive the 15 s refresh without a flash, and clearing the selection drops them', async () => {
  const { container, view, calls } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    assert.equal(byClass(container.querySelector('.tl-sel'), 'tl-act').length, 1);
    sess.renderSelection(); // what every refresh does
    assert.equal(byClass(container.querySelector('.tl-sel'), 'tl-act').length, 1, 'drawn at once from what is known');
    sess.setSelection(null);
    // nothing selected: the whole day is listed instead (its own range, so the old range's answer is not reused)
    assert.match(text(container.querySelector('.tl-sel')), /Whole day/);
    await sleep(260);
    assert.equal(calls.filter((c) => c.path === '/api/activities' && c.query && c.query.start).length, 2);
  } finally {
    view.destroy();
  }
});

test('render: with nothing selected the day lists all its activities, ticking assigns only the ticked ones, and a selection takes over', async () => {
  const { container, view, captured, calls } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  try {
    const sess = view._session();
    assert.equal(sess.selection, null);
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    assert.equal(panel.hidden, false, 'no selection and still the activities of the day');
    assert.match(text(panel), /Whole day/);
    assert.equal(byClass(panel, 'tl-act').length, 1, 'the same tree as for a selected range');
    const asked = calls.filter((c) => c.path === '/api/activities' && c.query && c.query.start);
    assert.equal(asked.length, 1);
    assert.equal(Number(asked[0].query.end) - Number(asked[0].query.start), 86400, 'the day, midnight to midnight');
    assert.match(text(byClass(panel, 'tl-act-hint')[0]), /Nothing is assigned until something is ticked/);
    assert.equal(buttons(panel, 'Clear selection').length, 0, 'there is no selection to clear');
    assert.equal(buttons(panel, 'Add as work or meeting block').length, 0);
    // one click must not assign the whole day
    const none = await view.assignSelection();
    assert.equal(none.changed, false);
    assert.equal(captured.assign.length, 0);
    // ticked rows are assigned, with the day as window
    tickBox(ariaBox(panel, 'Select AcmeLabs/web-portal'));
    await view.assignSelection();
    const args = captured.assign.at(-1);
    assert.equal(args.ranges, null);
    assert.equal(args.window.end - args.window.start, 86400);
    assert.deepEqual(args.clauses.map((c) => c.label), ['AcmeLabs/web-portal']);
    assert.equal(sess.selection, null, 'assigning from the day list keeps it a day list');
    // dragging a range replaces the day list, and clearing it brings the day back
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    assert.match(text(container.querySelector('.tl-sel')), /Selection 10:20–11:20/);
    await sleep(260);
    assert.match(text(byClass(container.querySelector('.tl-sel'), 'tl-act-hint')[0]), /Nothing ticked means the whole selection/);
    sess.setSelection(null);
    assert.match(text(container.querySelector('.tl-sel')), /Whole day/);
  } finally {
    view.destroy();
  }
});

/** A browser forgets how far a scrollable node was scrolled once it leaves the page: make the fake DOM do the same. */
function forgetScrollWhenDetached() {
  let owner = Object.getPrototypeOf(globalThis.document.createElement('div'));
  while (owner && !Object.prototype.hasOwnProperty.call(owner, 'removeChild')) owner = Object.getPrototypeOf(owner);
  const original = owner.removeChild;
  const reset = (n) => {
    if (n.scrollTop) n.scrollTop = 0;
    for (const c of n.childNodes || []) reset(c);
  };
  owner.removeChild = function removeChild(child) {
    reset(child);
    return original.call(this, child);
  };
  return () => { owner.removeChild = original; };
}

test('render: the 15 s refresh leaves the activities list of the selected range as it is (scroll, focus, ticks), it is not rebuilt', async () => {
  const { container, view } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  const undo = forgetScrollWhenDetached();
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    const act = byClass(panel, 'tl-act')[0];
    const body = byClass(act, 'tl-act-body')[0];
    const head = byClass(panel, 'tl-sel-head')[0];
    const box = ariaBox(panel, 'Select github.com');
    tickBox(box);
    box.focus();
    body.scrollTop = 120;
    sess.renderSelection(); // what every refresh does, with a day that says the same
    await sess.load({ quiet: true });
    await sleep(260);
    assert.equal(byClass(panel, 'tl-sel-head')[0], head, 'the card was not rebuilt: nothing in it had changed');
    assert.equal(byClass(panel, 'tl-act')[0], act);
    assert.equal(body.scrollTop, 120, 'the list is still where the user scrolled it');
    assert.equal(globalThis.document.activeElement, box, 'the keyboard focus stays on the same box');
    assert.equal(ariaBox(panel, 'Select github.com').checked, true, 'and so do the ticks');
  } finally {
    undo();
    view.destroy();
  }
});

test('render: a selection card whose numbers did change carries the scroll of the activities list over', async () => {
  const { container, view } = await mount({ extraRoutes: { 'GET /api/activities': (q) => (q.start ? GITHUB_TREE() : { groups: [] }) } });
  const undo = forgetScrollWhenDetached();
  try {
    const sess = view._session();
    sess.setSelection({ start: at('10:20'), end: at('11:20') });
    await sleep(260);
    const panel = container.querySelector('.tl-sel');
    const head = byClass(panel, 'tl-sel-head')[0];
    byClass(panel, 'tl-act-body')[0].scrollTop = 90;
    sess.selSig = 'the numbers moved'; // the card is built again: its head, its buttons, the list of main contexts
    sess.renderSelection();
    assert.notEqual(byClass(panel, 'tl-sel-head')[0], head, 'this time the card was rebuilt');
    const after = byClass(panel, 'tl-act-body')[0];
    assert.ok(after, 'the list is there at once, from what the day already knows');
    assert.equal(after.scrollTop, 90, 'and was not sent back to its top');
  } finally {
    undo();
    view.destroy();
  }
});

test('render: the chart can be zoomed in and out, panned, zoomed to the selection and reset', async () => {
  const { container, view } = await mount();
  try {
    const sess = view._session();
    const zin = byLabel(container, 'Zoom in');
    const zout = byLabel(container, 'Zoom out');
    const pan = byLabel(container, 'Move along the timeline');
    const whole = sess.viewAxis();
    assert.equal(zout.disabled, true, 'nothing to zoom out of yet');
    assert.equal(pan.parentNode.hidden, true, 'no slider while everything is shown');
    assert.equal(buttons(container, 'Show all')[0].hidden, true);
    assert.equal(buttons(container, 'Zoom to selection')[0].hidden, true, 'it needs a selection');

    zin.click();
    const half = sess.viewAxis();
    assert.ok(Math.abs((half.end - half.start) - (whole.end - whole.start) / 2) < 1, 'one click halves the window');
    assert.ok(half.start >= whole.start && half.end <= whole.end);
    assert.equal(zout.disabled, false);
    assert.equal(pan.parentNode.hidden, false);
    assert.match(text(container.querySelector('.tl-zoom-info')), /\d\d:\d\d–\d\d:\d\d/, 'the window is named');
    assert.equal(buttons(container, 'Show all')[0].hidden, false);

    pan.value = '1000';
    pan.dispatchEvent(fakeEvent('input'));
    const right = sess.viewAxis();
    assert.equal(right.end, whole.end, 'the slider at its end shows the end of the axis');
    pan.value = '0';
    pan.dispatchEvent(fakeEvent('input'));
    assert.equal(sess.viewAxis().start, whole.start);

    sess.setSelection({ start: at('11:20'), end: at('11:50') });
    const zsel = buttons(container, 'Zoom to selection')[0];
    assert.equal(zsel.hidden, false);
    zsel.click();
    const around = sess.viewAxis();
    assert.ok(around.start <= at('11:20') && around.end >= at('11:50'), 'the selection is inside the window');
    assert.ok(around.end - around.start < 3600, 'and it is close up');

    zout.click();
    zout.click();
    zout.click();
    zout.click();
    assert.deepEqual(sess.viewAxis(), whole, 'zooming out enough shows everything again');
    zin.click();
    buttons(container, 'Show all')[0].click();
    assert.deepEqual(sess.viewAxis(), whole);
    assert.equal(zout.disabled, true);
  } finally {
    view.destroy();
  }
});

test('render: the zoom survives the refresh, and changing "Fit to data" starts from the whole axis', async () => {
  const { container, view } = await mount();
  try {
    const sess = view._session();
    byLabel(container, 'Zoom in').click();
    const zoomed = sess.viewAxis();
    sess.renderChart(); // the 15 s refresh
    assert.deepEqual(sess.viewAxis(), zoomed);
    buttons(container, 'Fit to data')[0].click();
    assert.equal(sess.zoom, null);
    assert.equal(byLabel(container, 'Zoom out').disabled, true);
  } finally {
    view.destroy();
  }
});

test('render: Open windows is a folded side note below the main panels, not next to the details', async () => {
  const { container, view } = await mount();
  try {
    const wrap = container.querySelector('.tl-ow-wrap');
    assert.ok(wrap, 'the panel is in a folded section');
    assert.equal(wrap.tagName, 'DETAILS');
    assert.equal(wrap.hasAttribute('open'), false, 'folded until asked for');
    assert.ok(wrap.querySelector('.ow-panel'), 'the panel is still there and still works');
    const sections = [...container.querySelector('.tl-root').childNodes].filter((n) => n.nodeType === 1);
    assert.equal(sections[sections.length - 1], wrap, 'last on the page');
    assert.equal(container.querySelector('.tl-details').parentNode, container.querySelector('.tl-root'), 'the details panel has the full width');
  } finally {
    view.destroy();
  }
});

test('render: a block on a work branch of a repository offers "Link branch…"; main, no repository or pushed time do not', async () => {
  const { container, view } = await mount();
  const links = [];
  const saved = T.deps.openBranchLinkDialog;
  T.deps.openBranchLinkDialog = async (link, opts) => { links.push([link, opts]); return { changed: false }; };
  try {
    const repo = '/home/u/projects/atlas';
    const onBranch = slice('09:00', '10:00', { facets: { app: 'vscode', project: 'atlas', branch: 'task/apex-17-export', repo_path: repo } });
    buttons(showDetails(view, container, onBranch), 'Link branch…')[0].click();
    assert.deepEqual(links, [[{ repo_path: repo, branch: 'task/apex-17-export', wp_hint: null }, { seconds: 3600 }]]);
    const main = slice('09:00', '10:00', { facets: { app: 'vscode', project: 'atlas', branch: 'main', repo_path: repo } });
    assert.equal(buttons(showDetails(view, container, main), 'Link branch…').length, 0);
    assert.equal(buttons(showDetails(view, container, slice('09:00', '10:00')), 'Link branch…').length, 0, 'branch without a repository');
    const pushed = { ...onBranch, pushed: true, assignment: { ...RULE, push_id: 5, source: 'push' } };
    assert.equal(buttons(showDetails(view, container, pushed), 'Link branch…').length, 0);
  } finally {
    T.deps.openBranchLinkDialog = saved;
    view.destroy();
  }
});
