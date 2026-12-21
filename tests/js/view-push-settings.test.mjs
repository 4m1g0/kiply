// Push and Settings views mounted on the fake DOM against a fake daemon: regressions found by driving the real UI.
//  * "Include today" must make the preview request reach today (the daemon only plans today when it is inside the range)
//  * an older preview answer arriving late must not replace the plan of a newer request
//  * the results panel does not list every unticked entry as "Skipped"
//  * text from OpenProject / window titles is isolated, so a bidi override cannot reorder the numbers next to it
//  * first push: the one-entry rule comes first in the problem list and a button keeps just one ready entry
//  * the write-only API key and the secret calendar feeds do not stay in the form after a save
// Run: node --test tests/js/view-push-settings.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Push = (await import('../../kiply/web/views/push.js')).default;
const Settings = (await import('../../kiply/web/views/settings.js')).default;
const { todayStr, addDays } = await import('../../kiply/web/ui.js');

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');

const wp = (id, key, extra = {}) => ({ id, key, subject: `Subject ${key}`, project: { id: 1, name: 'P' }, status: 'In progress', status_closed: false, in_scope: true, can_log_time: true, ...extra });
const entry = (id, date, minutes, extra = {}) => ({ id, date, include: true, wp: wp(1234, 'APEX-17'), seconds: minutes * 60, minutes, hours: minutes / 60, comment: 'VS Code', activity: { id: 1, name: 'Development' },
  sources: [], warnings: [], errors: [], error_codes: [], allowed_overrides: [], ...extra });
const day = (date, extra = {}) => ({ date, tracked_minutes: 120, planned_minutes: 120, already_logged_minutes: 0, pending_ledger_minutes: 0, cap_minutes: 510, flagged: false, ledger_fetch_failed: false, is_weekend: false, is_today: false, warnings: [], ...extra });
const planOf = (entries, extra = {}) => ({ plan_id: 'p_1', from: '2026-12-01', to: '2026-12-02', entries, days: [day('2026-12-01')], unassigned: { seconds: 0, by_day: {} }, unplanned: {},
  matrix: { days: ['2026-12-01'], rows: [] }, blocking_errors: [], blocking_error_codes: [], notices: [], first_push: false, settings: { round_minutes: 15 }, ...extra });

async function mountPush(routes = {}) {
  resetBody();
  const calls = installFetch({
    'GET /api/settings': () => ({ push: { include_today: false, comment_detail: 'apps', min_entry_minutes: 15 } }),
    'GET /api/days': () => ({ days: [] }),
    'GET /api/pushes': () => ({ pushes: [] }),
    'GET /api/op/activities': () => ({ activities: [{ id: 1, name: 'Development' }] }),
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Push.render(container);
  await tick();
  return { container, calls };
}

const checkbox = (root) => findAll(root, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'checkbox')[0];
const dateInputs = (root) => findAll(root, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'date');

test('Include today moves the end of the range to today, so the daemon really plans today', async () => {
  const today = todayStr();
  const bodies = [];
  const { container } = await mountPush({ 'POST /api/push/preview': (q, body) => { bodies.push(body); return planOf([entry('e1', '2026-12-01', 60)]); } });
  try {
    const [, toIn] = dateInputs(container);
    assert.equal(toIn.value, addDays(today, -1), 'the default range ends yesterday');
    const box = checkbox(container);
    box.checked = true;
    box.dispatchEvent(fakeEvent('change'));
    assert.equal(toIn.value, today, 'ticking Include today shows today in the To date');
    buttons(container, 'Preview hours')[0].click();
    await tick();
    assert.equal(bodies.length, 1);
    assert.equal(bodies[0].to, today);
    assert.equal(bodies[0].include_today, true);
    box.checked = false;
    box.dispatchEvent(fakeEvent('change'));
    assert.equal(toIn.value, addDays(today, -1), 'unticking puts the end of the range back to yesterday');
    buttons(container, 'Preview hours')[0].click();
    await tick();
    assert.equal(bodies[1].to, addDays(today, -1));
    assert.equal(bodies[1].include_today, false);
    // picking another end date by hand drops the tick: the range no longer reaches today
    box.checked = true;
    box.dispatchEvent(fakeEvent('change'));
    toIn.value = addDays(today, -3);
    toIn.dispatchEvent(fakeEvent('change'));
    assert.equal(box.checked, false);
  } finally {
    Push.destroy();
  }
});

test('the Days tile and the Assign link describe the plan on screen, not the date inputs the user touched afterwards', async () => {
  const { container } = await mountPush({ 'POST /api/push/preview': () => planOf([entry('e1', '2026-12-01', 60)], { from: '2026-12-01', to: '2026-12-02', unassigned: { seconds: 600, by_day: { '2026-12-01': 600 } } }) });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    const [fromIn] = dateInputs(container);
    fromIn.value = '2026-11-01';
    fromIn.dispatchEvent(fakeEvent('change'));
    buttons(container, 'Preview again')[0].disabled = true; // not clicked: the plan must stay as it is
    const tiles = byClass(container, 'tile').map((t) => t.textContent);
    assert.match(tiles[2], /Tue 1 Dec to Wed 2 Dec/);
    const link = findAll(container, (n) => n.tagName === 'A' && (n.getAttribute('href') || '').startsWith('#/assign'))[0];
    assert.equal(link.getAttribute('href'), '#/assign?from=2026-12-01&to=2026-12-02');
  } finally {
    Push.destroy();
  }
});

test('a late answer to an older preview request does not replace the newer plan', async () => {
  const pending = [];
  const { container } = await mountPush({ 'POST /api/push/preview': () => new Promise((resolve) => pending.push(resolve)) });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    pending[0](planOf([entry('e0', '2026-12-01', 60, { wp: wp(1, 'FIRST-1') })]));
    await tick();
    assert.match(container.textContent, /FIRST-1/);
    const select = findAll(container, (n) => n.tagName === 'SELECT' && n.getAttribute('aria-label') === 'Comment style')[0];
    select.value = 'contexts';
    select.dispatchEvent(fakeEvent('change'));
    await tick();
    select.value = 'none';
    select.dispatchEvent(fakeEvent('change'));
    await tick();
    assert.equal(pending.length, 3, 'two refreshes are in flight');
    pending[2](planOf([entry('e3', '2026-12-01', 60, { wp: wp(3, 'THIRD-3') })]));
    await tick();
    pending[1](planOf([entry('e2', '2026-12-01', 60, { wp: wp(2, 'SECOND-2') })])); // the older answer arrives last
    await tick();
    assert.match(container.textContent, /THIRD-3/);
    assert.doesNotMatch(container.textContent, /SECOND-2/);
  } finally {
    Push.destroy();
  }
});

test('the results panel counts the unticked entries instead of listing each as Skipped', async () => {
  const sent = [];
  const entries = [entry('e1', '2026-12-01', 60), entry('e2', '2026-12-01', 30, { include: false, wp: wp(2, 'HB-2') }), entry('e3', '2026-12-01', 15, { include: false, wp: wp(3, 'HB-3') })];
  const { container } = await mountPush({
    'POST /api/push/preview': () => planOf(entries),
    'POST /api/push/execute': (q, body) => {
      sent.push(body);
      return { batch_id: 'b', created: 1, failed: 0, unknown: 0, results: [{ id: 'e1', status: 'created', op_time_entry_id: 9, minutes: 60 }, { id: 'e2', status: 'skipped', minutes: 30 }, { id: 'e3', status: 'skipped', minutes: 15 }] };
    },
  });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    buttons(container, 'Send to OpenProject')[0].click();
    await tick();
    assert.equal(dialogs().length, 1);
    buttons(dialogs()[0], 'Send 1 entry')[0].click();
    await tick(30);
    assert.equal(sent.length, 1);
    const rows = byClass(container, 'result-row');
    assert.equal(rows.length, 1, 'only the created entry has a row');
    assert.match(rows[0].textContent, /Created/);
    assert.match(container.textContent, /2 unticked entries were left alone/);
    assert.doesNotMatch(container.textContent, /Skipped/);
  } finally {
    Push.destroy();
  }
});

test('an unknown outcome is not buried under skipped rows and a single skipped entry reads correctly', async () => {
  const entries = [entry('e1', '2026-12-01', 60), entry('e2', '2026-12-01', 30, { include: false, wp: wp(2, 'HB-2') })];
  const { container } = await mountPush({
    'POST /api/push/preview': () => planOf(entries),
    'POST /api/push/execute': () => ({ batch_id: 'b', created: 0, failed: 0, unknown: 1, results: [{ id: 'e1', status: 'unknown', minutes: 60, error: 'HTTP 500' }, { id: 'e2', status: 'skipped', minutes: 30 }] }),
  });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    buttons(container, 'Send to OpenProject')[0].click();
    await tick();
    buttons(dialogs()[0], 'Send 1 entry')[0].click();
    await tick(30);
    assert.equal(byClass(container, 'result-row').length, 1);
    assert.match(container.textContent, /Outcome unknown/);
    assert.match(container.textContent, /1 unticked entry was left alone/);
  } finally {
    Push.destroy();
  }
});

test('each source label is its own isolated span, so a bidi override in a title cannot reorder the labels after it', async () => {
  const hostile = 'Terminal ‮/home/x';
  const { container } = await mountPush({ 'POST /api/push/preview': () => planOf([entry('e1', '2026-12-01', 60, { sources: [{ label: hostile, track: 'foreground', seconds: 1800 }, { label: 'VS Code · atlas', track: 'foreground', seconds: 1800 }] })]) });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    const sources = byClass(container, 'sources')[0];
    const spans = byClass(sources, 'break');
    assert.equal(spans.length, 2);
    assert.ok(spans[0].textContent.includes('‮'));
    assert.ok(!spans[1].textContent.includes('‮'));
  } finally {
    Push.destroy();
  }
});

test('first push: the one-entry rule leads the problem list and one click keeps only the smallest ready entry', async () => {
  const entries = [entry('e1', '2026-12-01', 120), entry('e2', '2026-12-01', 30, { wp: wp(2, 'HB-2') }), entry('e3', '2026-12-01', 15, { wp: wp(3, 'HB-3'), errors: ['Work package is outside the allowed project scope'], error_codes: ['out_of_scope'], allowed_overrides: ['scope'] })];
  const { container } = await mountPush({ 'POST /api/push/preview': () => planOf(entries, { first_push: true }) });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    const problems = byClass(container, 'notice-error')[0];
    const first = findAll(problems, (n) => n.tagName === 'LI')[0];
    assert.match(first.textContent, /first push is limited to one entry/);
    const keep = buttons(container, 'Keep only the smallest entry that is ready')[0];
    assert.ok(keep, 'the helper button is offered');
    keep.click();
    await tick();
    const boxes = findAll(container, (n) => n.tagName === 'INPUT' && (n.getAttribute('aria-label') || '').startsWith('Include '));
    assert.deepEqual(boxes.map((b) => b.checked), [false, true, false], 'HB-2 (30 min) is the smallest entry without a problem; HB-3 is smaller but out of scope');
    assert.equal(buttons(container, 'Keep only the smallest entry that is ready').length, 0);
    assert.equal(byClass(container, 'notice-error').length, 0, 'no problem is left');
  } finally {
    Push.destroy();
  }
});

// ------------------------------------------------------------------------------------------------ Settings

const SETTINGS = () => ({
  openproject: { base_url: 'https://op.example.org', api_key_set: false, api_key_source: null, allowed_project_ids: [100, 200, 300], trusted_hosts: ['op.example.org'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: [], no_title_domains: [], pwa_apps: {} },
  meetings: { calendar_ics_display: [], calendar_ics: [] },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {},
});

async function mountSettings(routes = {}) {
  resetBody();
  let current = SETTINGS();
  const puts = [];
  const calls = installFetch({
    'GET /api/settings': () => current,
    'PUT /api/settings': (q, body) => {
      puts.push(body);
      if (body.openproject && body.openproject.api_key) current = { ...current, openproject: { ...current.openproject, api_key_set: true, api_key_source: 'secrets' } };
      if (body.meetings && body.meetings.calendar_ics) current = { ...current, meetings: { ...current.meetings, calendar_ics_display: ['calendar.example.org/…'] } };
      return { restart_required: false };
    },
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  return { container, calls, puts };
}

const section = (container, id) => findAll(container, (n) => n.getAttribute('id') === `sec-${id}`)[0];
const submit = async (form) => {
  form.dispatchEvent(fakeEvent('submit'));
  await tick(30);
};

test('after the API key is saved nothing of it stays in the page and Save is disabled again', async () => {
  const { container, puts } = await mountSettings();
  try {
    const sec = section(container, 'openproject');
    const keyIn = findAll(sec, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === 'OpenProject API key')[0];
    const save = findAll(sec, (n) => n.tagName === 'BUTTON' && n.getAttribute('type') === 'submit')[0];
    assert.match(sec.textContent, /No API key yet/);
    keyIn.value = 'super-secret-key-0123456789';
    keyIn.dispatchEvent(fakeEvent('input'));
    assert.equal(save.disabled, false);
    await submit(findAll(sec, (n) => n.tagName === 'FORM')[0]);
    assert.equal(puts.length, 1);
    assert.equal(puts[0].openproject.api_key, 'super-secret-key-0123456789');
    assert.equal(keyIn.value, '', 'the key is gone from the input');
    assert.equal(save.disabled, true, 'nothing is left to save');
    assert.doesNotMatch(container.textContent, /super-secret/);
    assert.match(sec.textContent, /A key is stored in Kiply/, 'the state line now says a key is stored');
    assert.match(keyIn.getAttribute('placeholder'), /A key is stored/);
    const remove = buttons(sec, 'Remove stored key')[0];
    assert.equal(remove.hidden, false, 'the remove button appears once a key is stored');
  } finally {
    Settings.destroy();
  }
});

test('the secret calendar feed addresses are emptied from the textarea after a save and only their host summary remains', async () => {
  const { container, puts } = await mountSettings();
  try {
    const sec = section(container, 'meetings');
    const area = findAll(sec, (n) => n.tagName === 'TEXTAREA')[0];
    const save = findAll(sec, (n) => n.tagName === 'BUTTON' && n.getAttribute('type') === 'submit')[0];
    area.value = 'https://calendar.example.org/private/token-abcdef.ics';
    area.dispatchEvent(fakeEvent('input'));
    await submit(findAll(sec, (n) => n.tagName === 'FORM')[0]);
    assert.deepEqual(puts[0].meetings.calendar_ics, ['https://calendar.example.org/private/token-abcdef.ics']);
    assert.equal(area.value, '');
    assert.equal(save.disabled, true);
    assert.doesNotMatch(container.textContent, /token-abcdef/);
    assert.match(sec.textContent, /1 configured \(calendar\.example\.org/);
  } finally {
    Settings.destroy();
  }
});

test('typed text inside a sentence of the scrub offer is isolated from the words around it', async () => {
  const { container } = await mountSettings();
  try {
    const sec = section(container, 'tracking');
    const input = findAll(sec, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === 'Add to Ignored apps')[0];
    input.value = 'evil ‮ app';
    input.dispatchEvent(fakeEvent('keydown', { key: 'Enter' }));
    const save = findAll(sec, (n) => n.tagName === 'BUTTON' && n.getAttribute('type') === 'submit')[0];
    assert.equal(save.disabled, false);
    const pending = submit(findAll(sec, (n) => n.tagName === 'FORM')[0]);
    await tick(40);
    const dlg = dialogs()[0];
    assert.ok(dlg, 'the offer to remove stored data opened');
    const bdis = findAll(dlg, (n) => n.tagName === 'BDI');
    assert.equal(bdis.length, 1);
    assert.equal(bdis[0].textContent, 'evil ‮ app');
    buttons(dlg, 'Keep stored data')[0].click();
    await pending;
  } finally {
    Settings.destroy();
  }
});
