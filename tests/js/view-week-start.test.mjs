// ui.week_starts_monday applies everywhere and at once: Timeline used to read it once per page load (a change applied only after a
// reload) and Assign ignored it (its "This week" and "Last week" always started on Monday). ui.js keeps the setting, Settings
// forgets it when it saves, and every view reads it again.
// Run: node --test tests/js/view-week-start.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const UI = await import('../../kiply/web/ui.js');
const A = await import('../../kiply/web/views/assign.js');
const T = await import('../../kiply/web/views/timeline.js');
const Settings = (await import('../../kiply/web/views/settings.js')).default;
test.after(() => UI.stopStatusPolling());

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const DAY = '2026-12-03'; // a Thursday
let monday = true;
const SETTINGS = () => ({
  openproject: { base_url: 'https://openproject.acme.example', api_key_set: false, api_key_source: null, allowed_project_ids: [100], trusted_hosts: ['openproject.acme.example'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: [], no_title_domains: [], pwa_apps: {} },
  meetings: { calendar_ics_display: [], calendar_ics: [], teams_title_patterns: [], outlook_title_patterns: [] },
  push: {}, git: { roots: [] }, github: {}, integrations: {}, mcp: { enabled: false, exclude_apps: [] },
  ui: { week_starts_monday: monday, theme: 'auto' },
});
const EMPTY_DAY = { date: DAY, slices: [], meetings: [], evidence: [], open_tabs: [], by_app: [], by_wp: [], first_ts: null, last_ts: null, totals: {} };

function routes(extra = {}) {
  return installFetch({
    'GET /api/settings': () => SETTINGS(),
    'PUT /api/settings': (q, body) => { if (body.ui && 'week_starts_monday' in body.ui) monday = body.ui.week_starts_monday; return { restart_required: false }; },
    'GET /api/day': () => EMPTY_DAY,
    'GET /api/days': () => ({ days: [] }),
    'GET /api/suggestions': () => ({ suggestions: [] }),
    'GET /api/activities': () => ({ groups: [] }),
    'GET /api/open': () => ({ groups: [] }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
    ...extra,
  });
}

test('ui.js reads the setting once, forgets it on request, and weekRange follows it', async () => {
  monday = false;
  const calls = routes();
  UI.forgetWeekStart();
  assert.equal(await UI.weekStartsMonday(), false);
  assert.equal(await UI.weekStartsMonday(), false);
  assert.equal(calls.filter((c) => c.path === '/api/settings').length, 1, 'cached');
  assert.deepEqual(UI.weekRange(DAY, DAY), { from: '2026-11-29', to: DAY }, 'Sunday to today');
  assert.equal(UI.weekStartOf('2026-11-29'), '2026-11-29', 'a Sunday starts its own week');
  monday = true;
  UI.forgetWeekStart();
  assert.equal(await UI.weekStartsMonday(), true);
  assert.deepEqual(UI.weekRange(DAY, DAY), { from: '2026-11-30', to: DAY });
  assert.deepEqual(UI.weekRange(DAY, DAY, false), { from: '2026-11-29', to: DAY }, 'an explicit choice wins');
});

test('Assign: "This week" and "Last week" start on the day the setting says', () => {
  const ranges = (mondayStart) => Object.fromEntries(A.presetRanges(DAY, mondayStart).map((p) => [p.id, [p.from, p.to]]));
  assert.deepEqual(ranges(false).week, ['2026-11-29', DAY]);
  assert.deepEqual(ranges(false).lastweek, ['2026-11-22', '2026-11-28']);
  assert.deepEqual(A.presetRanges('2026-11-29', false).find((p) => p.id === 'lastweek').from, '2026-11-22', 'on a Sunday: the week before');
  assert.deepEqual(ranges(true).week, ['2026-11-30', DAY]);
  assert.deepEqual(ranges(true).lastweek, ['2026-11-23', '2026-11-29']);
});

async function timelineWeek() {
  resetBody();
  UI.state.day = DAY;
  UI.state.status = {};
  const calls = routes();
  T._resetWeekCache();
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await T.default.render(container, {});
  await tick();
  T.default.destroy();
  return calls.filter((c) => c.path === '/api/days').map((c) => c.query.from)[0];
}

async function saveWeekStart(value) {
  resetBody();
  routes();
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-appearance')[0];
  const label = findAll(sec, (n) => n.tagName === 'LABEL' && /Weeks start on Monday/.test(n.textContent))[0];
  const box = findAll(label, (n) => n.tagName === 'INPUT')[0];
  box.checked = value;
  box.dispatchEvent(fakeEvent('change'));
  findAll(sec, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
  await tick(60);
  Settings.destroy();
}

test('Timeline and Assign follow a change saved in Settings without a reload', async () => {
  monday = true;
  UI.forgetWeekStart();
  assert.equal(await timelineWeek(), '2026-11-30');
  await saveWeekStart(false);
  assert.equal(monday, false, 'the switch was saved');
  assert.equal(await timelineWeek(), '2026-11-29', 'the week strip now starts on Sunday');
  assert.equal(await UI.weekStartsMonday(), false);
  await saveWeekStart(true);
  assert.equal(await timelineWeek(), '2026-11-30');
});

test('the Assign view reads the setting before it builds its presets', async () => {
  monday = false;
  UI.forgetWeekStart();
  resetBody();
  routes();
  const today = UI.todayStr();
  UI.state.range = UI.weekRange(today, today, false); // what "This week" means with Sunday weeks
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await A.default.render(container, {});
  await tick();
  const thisWeek = findAll(container, (n) => n.tagName === 'BUTTON' && n.textContent === 'This week')[0];
  A.default.destroy();
  assert.ok(thisWeek, 'the preset is shown');
  assert.equal(thisWeek.getAttribute('aria-pressed'), 'true', 'the shown range is the Sunday week of today');
});
