// Claude Code sessions in the web UI: the informative Timeline lane (layout, legend, tooltip, details, the hint on unassigned
// time) and Settings > Integrations > Claude Code (preview and command only: the UI never writes ~/.claude/settings.json).
// Run: node --test tests/js/view-agents.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
const C = await import('../../kiply/web/charts.js');
const T = await import('../../kiply/web/views/timeline.js');
const UI = await import('../../kiply/web/ui.js');
const Settings = (await import('../../kiply/web/views/settings.js')).default;

const ts = (s) => new Date(s).getTime() / 1000;
const DAY = '2026-11-30'; // a Monday, always in the past
const at = (hhmm) => ts(`${DAY}T${hhmm}:00`);
const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));
const buttonsNamed = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const dialogsNow = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');

const BRANCH = 'task/apex-17-export';
const span = (a, b, over = {}) => ({
  id: 1,
  agent: 'claude-code',
  label: 'Claude Code',
  session: 'aaaaaaaa',
  start: at(a),
  end: at(b),
  seconds: at(b) - at(a),
  cwd: '/home/me/projects/atlas',
  repo_path: '/home/me/projects/atlas',
  project: 'atlas',
  branch: BRANCH,
  live: false,
  ...over,
});
const HARBOR = { id: 2, session: 'bbbbbbbb', cwd: '/home/me/projects/harbor', repo_path: '/home/me/projects/harbor', project: 'harbor', branch: null };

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
  facets: { app: 'vscode', project: 'atlas', branch: BRANCH },
  assignment: null,
  pushed: false,
  billable: true,
  ...over,
});
const RULE = { source: 'rule', rule_id: 3, rule_name: 'Atlas backend', manual_id: null, push_id: null, action: 'assign', wp_id: 4217, wp_key: 'APEX-17', wp_label: '#4217 Add CSV export to reports' };

function fixtureDay({ agents = true } = {}) {
  return {
    date: DAY,
    timezone: 'Europe/Madrid',
    first_ts: at('09:00'),
    last_ts: at('11:30'),
    dismissed: false,
    slices: [
      slice('09:00', '10:00', { assignment: RULE }),
      slice('10:00', '11:00', { app: 'chrome', label: 'Chrome · docs.acme.example', ctx_key: 'chrome|domain=docs.acme.example', title: null, facets: { app: 'chrome', domain: 'docs.acme.example' } }),
      slice('11:00', '11:30', { track: 'meeting', app: 'meeting', label: 'Meeting · Weekly sync', ctx_key: 'meeting|teams|Weekly sync', facets: { app: 'meeting', meeting: 'Weekly sync' } }),
    ],
    meetings: [{ id: 9, start: at('11:00'), end: at('11:30'), seconds: 1800, title: 'Weekly sync', app: 'teams', evidence: ['title'], weak: false, assignment: null, pushed_s: 0 }],
    agent_sessions: agents ? [span('09:30', '10:30'), span('10:20', '10:45', HARBOR)] : [],
    open_windows: [],
    open_tabs: [],
    evidence: [],
    quality: { gaps: [], chrome_without_site_s: 0 },
    totals: { tracked_s: 9000, active_s: 9000, billable_s: 9000, assigned_s: 3600, unassigned_s: 5400, ignored_s: 0, idle_s: 0, locked_s: 0, meeting_s: 1800, pushed_s: 0, pushable_s: 3600 },
    by_wp: [{ wp_id: 4217, label: '#4217 Add CSV export to reports', seconds: 3600, pushed_s: 0 }],
    by_app: [{ app: 'vscode', label: 'VS Code', seconds: 3600 }, { app: 'chrome', label: 'Chrome', seconds: 3600 }, { app: 'meeting', label: 'Meeting', seconds: 1800 }],
  };
}

// ------------------------------------------------------------------------------------------ the lane: pure layout

test('agentPlace and agentWhere name the project (or the folder) and the branch', () => {
  assert.equal(C.agentPlace(span('09:00', '10:00')), `atlas · ${BRANCH}`);
  assert.equal(C.agentPlace({ cwd: '/home/me/notes/', project: null, branch: null }), 'notes');
  assert.equal(T.agentWhere(span('09:00', '10:00')), `atlas (${BRANCH})`);
  assert.equal(T.agentWhere({ cwd: '/home/me/projects/harbor', branch: null }), 'harbor');
  assert.equal(T.agentWhere({}), 'a folder');
});

test('agentRuns lays parallel sessions end to end and merges what shows the same places', () => {
  const a = span('09:00', '10:00');
  const b = span('09:30', '10:30', HARBOR);
  const c = span('10:30', '11:00', { id: 3 }); // atlas again, right after: its own run (the places differ from the run before)
  const d = span('11:00', '11:20', { id: 4 }); // touching c, same place: merged
  const runs = C.agentRuns([b, d, a, c]);
  assert.deepEqual(runs.map((r) => [r.start, r.end, r.places]), [
    [at('09:00'), at('09:30'), [`atlas · ${BRANCH}`]],
    [at('09:30'), at('10:00'), [`atlas · ${BRANCH}`, 'harbor']],
    [at('10:00'), at('10:30'), ['harbor']],
    [at('10:30'), at('11:20'), [`atlas · ${BRANCH}`]],
  ]);
  assert.deepEqual(runs[1].spans.map((s) => s.id).sort(), [1, 2]);
  assert.deepEqual(runs[3].spans.map((s) => s.id), [3, 4]);
  for (let i = 1; i < runs.length; i += 1) assert.ok(runs[i].start >= runs[i - 1].end, 'never overlapping');
  assert.deepEqual(C.agentRuns([{ start: 5, end: 5 }, { start: NaN, end: 9 }, null]), []);
  assert.deepEqual(C.agentRuns(undefined), []);
});

const chartDay = (agents) => {
  const d = fixtureDay();
  return { axisStart: at('09:00'), axisEnd: at('12:00'), slices: d.slices, meetings: d.meetings, agents, gaps: [], evidence: [], now: NaN };
};

test('layoutTimeline adds the Claude Code lane below the meetings only when there are spans, and nothing else changes', () => {
  const without = C.layoutTimeline(chartDay([]), { width: 900 });
  assert.deepEqual(without.lanes.map((l) => l.id), ['screen', 'assign', 'meetings']);
  const withA = C.layoutTimeline(chartDay(fixtureDay().agent_sessions), { width: 900 });
  assert.deepEqual(withA.lanes.map((l) => l.id), ['screen', 'assign', 'meetings', 'agents']);
  assert.equal(withA.lanes.find((l) => l.id === 'agents').label, 'Claude Code');
  for (const k of ['runs', 'assign', 'meetings']) assert.deepEqual(withA.marks[k], without.marks[k], `${k}: the lane adds nothing to the other lanes`);
  const lane = withA.lanes.find((l) => l.id === 'agents');
  assert.deepEqual(withA.marks.agents.map((m) => m.y), withA.marks.agents.map(() => lane.y));
  assert.equal(withA.marks.agents.length, 3, 'atlas, atlas + harbor, harbor');
  assert.deepEqual(withA.marks.agents[1].agent.places, [`atlas · ${BRANCH}`, 'harbor']);
  assert.equal(C.layoutTimeline(chartDay(fixtureDay().agent_sessions), { width: 4000 }).marks.agents[1].text, '2 sessions');
  for (const m of withA.marks.agents) assert.ok(m.x >= withA.plot.x0 - 0.01 && m.x + m.w <= withA.plot.x1 + 0.01);
  // a span outside the axis draws nothing and keeps the lane away
  assert.deepEqual(C.layoutTimeline(chartDay([span('07:00', '08:00')]), { width: 900 }).lanes.map((l) => l.id), ['screen', 'assign', 'meetings']);
});

test('describeAt reports the Claude Code spans under the pointer, and the chart draws them', () => {
  const data = chartDay(fixtureDay().agent_sessions);
  assert.deepEqual(C.describeAt(data, at('10:25')).agents.map((a) => a.project), ['atlas', 'harbor']);
  assert.deepEqual(C.describeAt(data, at('09:10')).agents, []);
  const chart = C.createTimelineChart({ tooltipRows: () => [] });
  chart.node.clientWidth = 900;
  globalThis.document.body.appendChild(chart.node);
  chart.setData(data);
  try {
    const rects = findAll(chart.node, (n) => n.tagName === 'rect' && hasClass(n, 'ch-agent'));
    assert.equal(rects.length, 3);
    assert.ok(findAll(chart.node, (n) => n.tagName === 'text' && n.textContent === `atlas · ${BRANCH}`).length >= 1);
  } finally {
    chart.destroy();
  }
});

test('legend and tooltip: an informative entry only when there are spans, one row per session under the pointer', () => {
  const entry = T.legendItems(fixtureDay()).find((i) => i.kind === 'agent');
  assert.deepEqual(entry, { label: 'Claude Code working (informative, adds no time)', kind: 'agent' });
  assert.equal(T.legendItems(fixtureDay({ agents: false })).some((i) => i.kind === 'agent'), false);
  const ul = C.legend([entry]);
  assert.equal(byClass(ul, 'ch-sw-agent').length, 1);
  const day = fixtureDay();
  const rows = T.tooltipRowsFor({ slice: day.slices[1], meeting: null, agents: day.agent_sessions, gap: null, evidence: [] });
  assert.deepEqual(rows.filter((r) => r.label.startsWith('Claude Code')).map((r) => [r.label, r.value]), [[`Claude Code · atlas · ${BRANCH}`, '1h 00m'], ['Claude Code · harbor', '25m']]);
  assert.equal(T.tooltipRowsFor({ slice: day.slices[1], evidence: [] }).some((r) => /Claude/.test(r.label)), false);
});

test('agentSpansOver: the spans under a stretch of time, the largest overlap first', () => {
  const day = fixtureDay();
  assert.deepEqual(T.agentSpansOver(day, at('10:00'), at('11:00')).map((a) => [a.project, a.overlap_s]), [['atlas', 1800], ['harbor', 1500]]);
  assert.deepEqual(T.agentSpansOver(day, at('11:00'), at('11:30')), []);
  assert.deepEqual(T.agentSpansOf({}), []);
  assert.deepEqual(T.agentSpansOf({ agent_sessions: 'nope' }), []);
});

// ------------------------------------------------------------------------------------------ the Timeline view

async function mountTimeline(dayPayload) {
  resetBody();
  UI.state.day = DAY;
  UI.state.status = { openproject: { base_url: 'https://op.example.com' } };
  const calls = installFetch({
    'GET /api/day': () => dayPayload,
    'GET /api/days': () => ({ days: [{ date: DAY, tracked_s: 9000, assigned_s: 3600, unassigned_s: 5400, ignored_s: 0, idle_s: 0, meeting_s: 1800, pushed_s: 0, pushable_s: 3600, is_weekend: false, dismissed: false }] }),
    'GET /api/settings': () => ({ ui: { week_starts_monday: true } }),
    'GET /api/suggestions': () => ({ suggestions: [] }),
    'GET /api/activities': () => ({ groups: [] }),
    'GET /api/open': () => ({ ts: at('10:00'), groups: [] }),
  });
  T._resetWeekPref();
  T._resetWeekCache();
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  const view = T.default;
  await view.render(container, {});
  return { container, view, calls };
}

test('render: the lane and its legend entry show, and the run table and tiles stay those of the screen lane', async () => {
  const plain = await mountTimeline(fixtureDay({ agents: false }));
  let rowsWithout;
  let tilesWithout;
  try {
    assert.equal(byClass(plain.container, 'ch-agent').length, 0);
    assert.doesNotMatch(plain.container.textContent, /Claude Code/);
    rowsWithout = findAll(plain.container, (n) => n.tagName === 'TR').map((r) => r.textContent);
    tilesWithout = byClass(plain.container, 'tile').map((t) => t.textContent);
  } finally {
    plain.view.destroy();
  }
  const { container, view } = await mountTimeline(fixtureDay());
  try {
    assert.equal(byClass(container, 'ch-agent').length, 3);
    assert.ok(findAll(container, (n) => n.tagName === 'text' && n.textContent === 'Claude Code').length === 1, 'the lane label');
    assert.match(byClass(container, 'ch-legend')[0].textContent, /Claude Code working \(informative, adds no time\)/);
    assert.deepEqual(findAll(container, (n) => n.tagName === 'TR').map((r) => r.textContent), rowsWithout, 'no run, row or total from the lane');
    assert.deepEqual(byClass(container, 'tile').map((t) => t.textContent), tilesWithout);
  } finally {
    view.destroy();
  }
});

test('render: details list the sessions, say they add no time, and unassigned screen time gets a hint that assigns nothing', async () => {
  const day = fixtureDay();
  const { container, view, calls } = await mountTimeline(day);
  try {
    const sess = view._session();
    sess.detailInfo = { slice: day.slices[1], meeting: null, agents: day.agent_sessions, gap: null, evidence: [] };
    sess.renderDetails();
    const det = container.querySelector('.tl-details');
    assert.match(det.textContent, /2 Claude Code sessions were working/);
    assert.match(det.textContent, /atlas \(task\/apex-17-export\) · \/home\/me\/projects\/atlas/);
    assert.match(det.textContent, /10:20–10:45 · 25m/);
    assert.match(det.textContent, /Informative only: this lane adds no time/);
    const hint = byClass(det, 'tl-agent-hint')[0];
    assert.equal(hint.textContent, `Meanwhile Claude Code worked in atlas (${BRANCH}), harbor. A hint only: it assigns nothing.`);
    // assigned time and meetings get no hint; a single live session reads "now"
    sess.detailInfo = { slice: day.slices[0], meeting: null, agents: [{ ...day.agent_sessions[0], live: true }], gap: null, evidence: [] };
    sess.renderDetails();
    const det2 = container.querySelector('.tl-details');
    assert.equal(byClass(det2, 'tl-agent-hint').length, 0);
    assert.match(det2.textContent, /Claude Code was working/);
    assert.match(det2.textContent, /09:30–now/);
    sess.detailInfo = { slice: day.slices[2], meeting: day.meetings[0], agents: [], gap: null, evidence: [] };
    sess.renderDetails();
    assert.equal(byClass(container.querySelector('.tl-details'), 'tl-agent-hint').length, 0);
    assert.equal(calls.filter((c) => c.method !== 'GET').length, 0, 'showing evidence never assigns');
  } finally {
    view.destroy();
  }
});

test('render: hostile project and branch names stay text', async () => {
  const day = fixtureDay();
  day.agent_sessions = [span('10:00', '10:30', { project: '<img src=x onerror=alert(1)>', branch: '<b>x</b>' })];
  const { container, view } = await mountTimeline(day);
  try {
    const sess = view._session();
    sess.detailInfo = { slice: day.slices[1], meeting: null, agents: day.agent_sessions, gap: null, evidence: [] };
    sess.renderDetails();
    assert.match(container.querySelector('.tl-details').textContent, /<img src=x onerror=alert\(1\)> \(<b>x<\/b>\)/);
    assert.equal(findAll(container, (n) => n.tagName === 'IMG' || n.tagName === 'B').length, 0);
  } finally {
    view.destroy();
  }
});

// ------------------------------------------------------------------------------------------ Settings > Integrations

const NOT_INSTALLED = {
  action: 'install',
  settings_path: '~/.claude/settings.json',
  command: '/home/me/.local/bin/kiply hook',
  readable: true,
  installed: false,
  partial: false,
  can_apply: true,
  can_uninstall: false,
  changes: true,
  reason: '',
  diff_preview: '+    "UserPromptSubmit": [\n+          "command": "/home/me/.local/bin/kiply hook",',
  reformats: false,
  install_command: '/home/me/.local/bin/kiply hook install',
  uninstall_command: '/home/me/.local/bin/kiply hook uninstall',
  last_event_age_s: null,
  ignored: false,
};

async function mountSettings(claude) {
  resetBody();
  const calls = installFetch({
    'GET /api/settings': () => ({ openproject: { base_url: 'https://op.example.org', api_key_set: false, allowed_project_ids: [100], trusted_hosts: [] }, tracking: {}, meetings: {}, push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {} }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, has_window_title: true, can_apply: false, settings_path: '/x/settings.json' }),
    'GET /api/integrations/claude-code': () => claude,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-integrations')[0];
  const block = sec.textContent.slice(sec.textContent.indexOf('Claude CodeShows on the Timeline'));
  return { container, sec, block, calls };
}

test('Settings: "Set up Claude Code" previews the change and hands over the command; nothing is posted', async () => {
  const { sec, block, calls } = await mountSettings(NOT_INSTALLED);
  let copied = null;
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: { writeText: async (t) => { copied = t; } } } });
  try {
    assert.match(block, /Claude Code sessions are not recorded/);
    assert.match(block, /Settings file: ~\/\.claude\/settings\.json/);
    assert.doesNotMatch(block, /null|undefined|Last event/);
    assert.equal(buttonsNamed(sec, 'Remove').length, 0);
    buttonsNamed(sec, 'Set up Claude Code')[0].click();
    await tick();
    const dlg = dialogsNow()[0];
    assert.ok(dlg, 'the preview dialog');
    const pre = findAll(dlg, (n) => n.tagName === 'PRE')[0];
    assert.equal(pre.textContent, NOT_INSTALLED.diff_preview);
    assert.match(dlg.textContent, /never your prompts, the transcript or what the tools read or write/);
    assert.match(dlg.textContent, /\/home\/me\/\.local\/bin\/kiply hook install/);
    buttonsNamed(dlg, 'Copy the command')[0].click();
    await tick();
    assert.equal(copied, NOT_INSTALLED.install_command);
    assert.deepEqual(calls.filter((c) => c.method !== 'GET').map((c) => c.path), [], 'the UI never writes Claude Code settings');
  } finally {
    Reflect.deleteProperty(globalThis, 'navigator');
    Settings.destroy();
  }
});

test('Settings: installed hooks can be removed with the uninstall command; out-of-date and unreadable states say so', async () => {
  const installed = { ...NOT_INSTALLED, installed: true, can_apply: false, can_uninstall: true, changes: false, diff_preview: '', last_event_age_s: 120 };
  let ctx = await mountSettings(installed);
  try {
    assert.match(ctx.block, /The Claude Code hooks are installed/);
    assert.match(ctx.block, /Last event from Claude Code: /);
    assert.equal(buttonsNamed(ctx.sec, 'Set up Claude Code').length, 0);
    buttonsNamed(ctx.sec, 'Remove')[0].click();
    await tick();
    const dlg = dialogsNow()[0];
    assert.match(dlg.textContent, /\/home\/me\/\.local\/bin\/kiply hook uninstall/);
    assert.equal(findAll(dlg, (n) => n.tagName === 'PRE').length, 0);
    buttonsNamed(dlg, 'Cancel')[0].click();
  } finally {
    Settings.destroy();
  }
  ctx = await mountSettings({ ...NOT_INSTALLED, partial: true, can_uninstall: true, ignored: true });
  try {
    assert.match(ctx.block, /missing or out of date/);
    assert.match(ctx.block, /Ignore apps names Claude Code/);
    assert.equal(buttonsNamed(ctx.sec, 'Set up Claude Code').length, 1);
    assert.equal(buttonsNamed(ctx.sec, 'Remove').length, 1);
  } finally {
    Settings.destroy();
  }
  ctx = await mountSettings({ ...NOT_INSTALLED, readable: false, can_apply: false, changes: false, diff_preview: '', reason: '~/.claude not found: is Claude Code installed?' });
  try {
    assert.match(ctx.block, /is Claude Code installed\?/);
    assert.equal(buttonsNamed(ctx.sec, 'Set up Claude Code').length + buttonsNamed(ctx.sec, 'Remove').length, 0);
    assert.equal(buttonsNamed(ctx.sec, 'Check again').length, 1);
  } finally {
    Settings.destroy();
  }
});
