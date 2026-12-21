// The tracking schedule (tracking.schedule) and the daily digest (notifications.*) in Settings, and the header text for a
// pause that comes from the schedule:
//  * the schedule editor is in Settings > Tracking, off by default, explains itself in plain words and saves the whole object
//  * an enabled schedule without days, or a broken time, is refused before the round trip
//  * the digest switch and time save exactly their keys
//  * the header says "Outside schedule until ..." and the pause menu does not offer Resume for it
// Run: node --test tests/js/view-settings-schedule.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Settings = (await import('../../kiply/web/views/settings.js')).default;
const S = await import('../../kiply/web/views/settings.js');
const Shell = await import('../../kiply/web/shell_logic.js');

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const local = (y, m, d, hh, mm) => new Date(y, m - 1, d, hh, mm).getTime() / 1000;
const SCHEDULE = { enabled: false, days: ['mon', 'tue', 'wed', 'thu', 'fri'], start: '08:00', end: '19:00' };
const SETTINGS = (schedule = SCHEDULE, notifications = { daily_digest: false, daily_digest_time: '18:00' }) => ({
  openproject: { base_url: 'https://openproject.acme.example', api_key_set: false, api_key_source: null, allowed_project_ids: [100], trusted_hosts: ['openproject.acme.example'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: ['outlook'], no_title_domains: [], pwa_apps: {}, mail_details: true, schedule },
  meetings: { calendar_ics_display: [], calendar_ics: [], teams_title_patterns: [], outlook_title_patterns: [] },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {}, mcp: { enabled: false, exclude_apps: [] }, notifications,
});

async function mount(settings = SETTINGS()) {
  resetBody();
  const puts = [];
  installFetch({
    'GET /api/settings': () => JSON.parse(JSON.stringify(settings)),
    'PUT /api/settings': async (q, body) => { puts.push(body); return { restart_required: false }; },
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  return { container, puts };
}

function scheduleCtx(container) {
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-tracking')[0];
  const fs = findAll(sec, (n) => n.tagName === 'FIELDSET' && /^Tracking schedule/.test(n.textContent))[0];
  const inputs = findAll(fs, (n) => n.tagName === 'INPUT');
  const boxes = inputs.filter((n) => n.getAttribute('type') === 'checkbox');
  const times = inputs.filter((n) => n.getAttribute('type') === 'time');
  const day = (name) => boxes.find((b) => b.getAttribute('aria-label') === name);
  const summary = findAll(fs, (n) => n.getAttribute('role') === 'status')[0];
  return { sec, fs, enabled: boxes[0], day, start: times[0], end: times[1], summary, form: findAll(sec, (n) => n.tagName === 'FORM')[0] };
}

const change = (node, type = 'change') => node.dispatchEvent(fakeEvent(type));

test('scheduleSummary says what the schedule does in plain words', () => {
  assert.match(S.scheduleSummary(SCHEDULE), /^Off/);
  assert.equal(S.scheduleSummary({ ...SCHEDULE, enabled: true }), 'Records Mon, Tue, Wed, Thu, Fri from 08:00 to 19:00. Nothing is recorded outside those hours.');
  assert.equal(S.scheduleSummary({ enabled: true, days: ['mon'], start: '22:00', end: '06:00' }), 'Records Mon from 22:00 to 06:00, ending the next morning. Nothing is recorded outside those hours.');
  assert.match(S.scheduleSummary({ enabled: true, days: ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'], start: '00:00', end: '00:00' }), /every day for 24 hours from 00:00/);
  assert.equal(S.scheduleSummary({ enabled: true, days: [], start: '08:00', end: '19:00' }), 'Choose at least one day.');
  assert.deepEqual(S.SCHEDULE_DEFAULT, SCHEDULE, 'mirrors config.DEFAULTS');
});

test('scheduleProblem mirrors the daemon refusals', () => {
  assert.equal(S.scheduleProblem({ ...SCHEDULE, enabled: true }), null);
  assert.equal(S.scheduleProblem({ ...SCHEDULE, days: [] }), null, 'no days is fine while it is off');
  assert.match(S.scheduleProblem({ ...SCHEDULE, enabled: true, days: [] }), /at least one day/);
  for (const bad of ['8:00', '24:00', '', '12:60']) assert.match(S.scheduleProblem({ ...SCHEDULE, start: bad }), /HH:MM/, bad);
});

test('the editor is in Settings > Tracking, off by default, with the explanation', async () => {
  const { container } = await mount();
  const c = scheduleCtx(container);
  assert.ok(c.fs, 'a Tracking schedule fieldset');
  assert.equal(c.enabled.checked, false);
  assert.equal(c.start.value, '08:00');
  assert.equal(c.end.value, '19:00');
  assert.equal(c.day('Mon').checked, true);
  assert.equal(c.day('Sat').checked, false);
  const text = c.fs.textContent;
  assert.match(text, /exactly as during a pause/);
  assert.match(text, /past midnight/);
  assert.match(text, /24 hours/);
  assert.match(c.summary.textContent, /^Off/);
});

test('turning it on and saving sends the whole schedule, and the summary follows the controls', async () => {
  const { container, puts } = await mount();
  const c = scheduleCtx(container);
  c.enabled.checked = true;
  change(c.enabled);
  c.day('Fri').checked = false;
  change(c.day('Fri'));
  c.day('Sat').checked = true;
  change(c.day('Sat'));
  c.start.value = '22:00';
  change(c.start, 'input');
  c.end.value = '06:00';
  change(c.end, 'input');
  assert.match(c.summary.textContent, /Records Mon, Tue, Wed, Thu, Sat from 22:00 to 06:00, ending the next morning/);
  change(c.form, 'submit');
  await tick(40);
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0], { tracking: { schedule: { enabled: true, days: ['mon', 'tue', 'wed', 'thu', 'sat'], start: '22:00', end: '06:00' } } });
});

test('an enabled schedule without days is not sent', async () => {
  const { container, puts } = await mount();
  const c = scheduleCtx(container);
  c.enabled.checked = true;
  change(c.enabled);
  for (const d of ['Mon', 'Tue', 'Wed', 'Thu', 'Fri']) {
    c.day(d).checked = false;
    change(c.day(d));
  }
  change(c.form, 'submit');
  await tick(40);
  assert.equal(puts.length, 0);
  assert.match(c.sec.textContent, /choose at least one day/);
});

test('a saved schedule is shown as saved', async () => {
  const { container } = await mount(SETTINGS({ enabled: true, days: ['sun'], start: '09:30', end: '13:00' }));
  const c = scheduleCtx(container);
  assert.equal(c.enabled.checked, true);
  assert.equal(c.day('Sun').checked, true);
  assert.equal(c.day('Mon').checked, false);
  assert.equal(c.start.value, '09:30');
  assert.match(c.summary.textContent, /Records Sun from 09:30 to 13:00/);
});

test('the daily digest switch and time save exactly their keys', async () => {
  const { container, puts } = await mount();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-notifications')[0];
  assert.ok(sec, 'a Notifications section');
  const box = findAll(sec, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'checkbox')[0];
  const time = findAll(sec, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'time')[0];
  assert.equal(box.checked, false);
  assert.equal(time.value, '18:00');
  assert.match(sec.textContent, /ready to push/);
  box.checked = true;
  change(box);
  time.value = '17:45';
  change(time, 'input');
  change(findAll(sec, (n) => n.tagName === 'FORM')[0], 'submit');
  await tick(40);
  assert.deepEqual(puts, [{ notifications: { daily_digest: true, daily_digest_time: '17:45' } }]);
});

test('the header names a schedule pause, and Resume is only offered for a real pause', () => {
  const now = local(2026, 12, 4, 20, 0);
  assert.equal(Shell.pausedUntilText(local(2026, 12, 7, 8, 0), now, 'schedule'), 'Outside schedule until Mon 7 Dec 08:00');
  assert.equal(Shell.pausedUntilText(local(2026, 12, 5, 8, 0), now, 'schedule'), 'Outside schedule until tomorrow 08:00');
  assert.equal(Shell.pausedUntilText(local(2026, 12, 4, 20, 30), now, 'manual'), 'Paused until 20:30');
  assert.equal(Shell.pausedUntilText(local(2026, 12, 4, 20, 30), now), 'Paused until 20:30');
  const status = (reason) => ({ now, paused_until: local(2026, 12, 7, 8, 0), pause_reason: reason, tracker: {} });
  assert.equal(Shell.trackerState(status('schedule')), 'paused');
  assert.equal(Shell.canResume(status('schedule')), false);
  assert.equal(Shell.canResume(status('manual')), true);
  assert.equal(Shell.canResume(status(undefined)), true, 'a daemon without pause_reason: every pause is manual');
  assert.equal(Shell.canResume({ now, paused_until: null, tracker: { window_source: { connected: true } } }), false);
});
