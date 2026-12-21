// The Activity list of the Push preview and the default activity of Settings, mounted on the fake DOM against a fake daemon.
//  * the plan carries the activities of every entry (`activity_options`): the list is full as soon as the preview appears and
//    nothing is requested afterwards
//  * a list OpenProject could not give says so and offers a retry; a project without activities says that instead of showing
//    an empty list that looks like "still loading"
//  * an older daemon (no `activity_options`) still gets its lists fetched after the preview
//  * Settings lists the activities without asking for a work package
// Run: node --test tests/js/view-push-activities.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Push = (await import('../../kiply/web/views/push.js')).default;
const { activityListState } = await import('../../kiply/web/views/push.js');
const Settings = (await import('../../kiply/web/views/settings.js')).default;

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const activitySelects = (root) => findAll(root, (n) => n.tagName === 'SELECT' && (n.getAttribute('aria-label') || '').startsWith('Activity for'));
const optionTexts = (select) => findAll(select, (n) => n.tagName === 'OPTION').map((o) => o.textContent.trim());

const wp = (id, key, extra = {}) => ({ id, key, subject: `Subject ${key}`, project: { id: 320, name: 'Apex Platform' }, status: 'In progress', status_closed: false, in_scope: true, can_log_time: true, ...extra });
const entry = (id, date, minutes, extra = {}) => ({ id, date, include: true, wp: wp(1234, 'APEX-17'), seconds: minutes * 60, minutes, hours: minutes / 60, comment: 'VS Code', activity: null, activity_required: true,
  sources: [], warnings: [], errors: [], error_codes: [], allowed_overrides: [], ...extra });
const day = (date) => ({ date, tracked_minutes: 120, planned_minutes: 120, already_logged_minutes: 0, pending_ledger_minutes: 0, carry_credit_minutes: 0, cap_minutes: 510, flagged: false,
  ledger_fetch_failed: false, is_weekend: false, is_today: false, warnings: [] });
const planOf = (entries) => ({ plan_id: 'p_1', from: '2026-12-01', to: '2026-12-01', entries, days: [day('2026-12-01')], unassigned: { seconds: 0, by_day: {} }, unplanned: {},
  matrix: { days: ['2026-12-01'], rows: [] }, blocking_errors: [], blocking_error_codes: [], notices: [], first_push: false, settings: { round_minutes: 15 } });

const ENGINEERING = { id: 116, name: 'Engineering' };
const MEETING = { id: 117, name: 'Meeting' };

async function mountPush(plan, routes = {}) {
  resetBody();
  const calls = installFetch({
    'GET /api/settings': () => ({ push: { include_today: false, comment_detail: 'apps', min_entry_minutes: 15 } }),
    'GET /api/days': () => ({ days: [] }),
    'GET /api/pushes': () => ({ pushes: [] }),
    'POST /api/push/preview': () => plan,
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Push.render(container);
  await tick();
  buttons(container, 'Preview hours')[0].click();
  await tick(40);
  return { container, calls };
}

const activityCalls = (calls) => calls.filter((c) => c.method === 'GET' && c.path === '/api/op/activities');

test('activityListState tells loading, failed, none and ready apart', () => {
  assert.equal(activityListState(undefined), 'loading');
  assert.equal(activityListState(null), 'failed');
  assert.equal(activityListState([]), 'none');
  assert.equal(activityListState([ENGINEERING]), 'ready');
});

test('the plan fills the Activity list of every entry and no activity request is made', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60, { activity_options: [ENGINEERING, MEETING] })]);
  const { container, calls } = await mountPush(plan);
  try {
    const [select] = activitySelects(container);
    assert.ok(select, 'the entry has an Activity list');
    assert.deepEqual(optionTexts(select), ['— choose —', 'Engineering', 'Meeting']);
    assert.equal(activityCalls(calls).length, 0, 'the plan already said what is available');
    assert.equal(byClass(container, 'hint').filter((n) => /activit/i.test(n.textContent)).length, 0, 'nothing to warn about');
  } finally {
    Push.destroy();
  }
});

test('a list OpenProject could not give says so and Try again asks once more', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60, { activity_options: null })]);
  let answers = 0;
  const { container, calls } = await mountPush(plan, {
    'GET /api/op/activities': () => {
      answers += 1;
      return { activities: [ENGINEERING] };
    },
  });
  try {
    const [select] = activitySelects(container);
    assert.equal(optionTexts(select)[0], 'Could not load activities');
    assert.match(container.textContent, /Could not read the activities from OpenProject/);
    assert.equal(activityCalls(calls).length, 0, 'a failure the daemon reported is not hidden by asking again by itself');
    buttons(container, 'Try again')[0].click();
    await tick(40);
    assert.equal(answers, 1);
    assert.deepEqual(optionTexts(activitySelects(container)[0]), ['— choose —', 'Engineering']);
    assert.doesNotMatch(container.textContent, /Could not read the activities/);
  } finally {
    Push.destroy();
  }
});

test('a project without any activity says so instead of showing an empty list', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60, { activity_options: [] })]);
  const { container } = await mountPush(plan);
  try {
    const [select] = activitySelects(container);
    assert.equal(optionTexts(select)[0], 'No activity available');
    assert.match(container.textContent, /OpenProject offers no time activity for the project "Apex Platform"/);
  } finally {
    Push.destroy();
  }
});

test('an older daemon that sends no activity_options still gets its lists fetched after the preview', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60)]);
  const { container, calls } = await mountPush(plan, { 'GET /api/op/activities': () => ({ activities: [ENGINEERING, MEETING] }) });
  try {
    assert.equal(activityCalls(calls).length, 1);
    assert.deepEqual(optionTexts(activitySelects(container)[0]), ['— choose —', 'Engineering', 'Meeting']);
  } finally {
    Push.destroy();
  }
});

// ------------------------------------------------------------------------------------------------ Settings

const SETTINGS = () => ({
  openproject: { base_url: 'https://op.example.org', api_key_set: true, api_key_source: 'secrets', allowed_project_ids: [100], trusted_hosts: ['op.example.org'], default_activity_id: null, activity_by_project: {} },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: [], no_title_domains: [], pwa_apps: {} },
  meetings: { calendar_ics_display: [], calendar_ics: [] },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {},
});

async function mountSettings(routes = {}) {
  resetBody();
  const calls = installFetch({
    'GET /api/settings': () => SETTINGS(),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick(40);
  return { container, calls };
}

const activityPicker = (container) => findAll(container, (n) => n.tagName === 'SELECT' && n.getAttribute('aria-label') === 'Activities in OpenProject')[0];

test('Settings lists the activities of OpenProject by itself, without asking for a work package', async () => {
  const { container, calls } = await mountSettings({ 'GET /api/op/activities': () => ({ activities: [ENGINEERING, MEETING] }) });
  try {
    const picker = activityPicker(container);
    assert.ok(picker, 'there is an activity list');
    assert.deepEqual(optionTexts(picker), ['Pick an activity…', 'Engineering (id 116)', 'Meeting (id 117)']);
    assert.equal(picker.disabled, false);
    const [call] = activityCalls(calls);
    assert.deepEqual(call.query || {}, {}, 'no wp_id is sent');
    assert.equal(findAll(container, (n) => n.tagName === 'INPUT' && /Work package to load activities from/.test(n.getAttribute('aria-label') || '')).length, 0, 'no work package id is asked for');
    assert.equal(buttons(container, 'Load activities').length, 0);
  } finally {
    Settings.destroy && Settings.destroy();
  }
});

test('Settings says why the activity list is empty or unavailable', async () => {
  const empty = await mountSettings({ 'GET /api/op/activities': () => ({ activities: [] }) });
  assert.deepEqual(optionTexts(activityPicker(empty.container)), ['No activities found']);
  assert.match(empty.container.textContent, /no time activity that is enabled in a project/);
  const down = await mountSettings({ 'GET /api/op/activities': () => ({ __status: 400, json: { error: { code: 'op_not_configured', message: 'OpenProject is not configured', details: {} } } }) });
  assert.deepEqual(optionTexts(activityPicker(down.container)), ['Could not load activities']);
  assert.match(down.container.textContent, /OpenProject is not configured/);
  assert.equal(activityPicker(down.container).disabled, true);
});
