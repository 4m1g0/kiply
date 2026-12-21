// Push view, history and recovery path, mounted on the fake DOM against a fake daemon.
//  * G5: a ledger row that is being sent right now (in_flight) cannot be settled by hand; Re-check asks OpenProject once;
//    releasing a row that has a look-alike entry (409 entry_may_exist) and confirming an entry that differs (409
//    entry_mismatch) each need a second, explicit confirmation that sends the matching acknowledge_* flag.
//  * G5: the preview shows the carried-over items (unplanned.small_items) and the day's carry credit.
//  * G9: a remainder of unassigned time below one minute is not offered for assignment.
//  * G3: the History verify audit works for a ledger older than 31 days and says what it did not check.
// Run: node --test tests/js/view-push-recovery.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Push = (await import('../../kiply/web/views/push.js')).default;
const { todayStr, addDays } = await import('../../kiply/web/ui.js');

const TODAY = todayStr();
const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const toasts = () => byClass(globalThis.document.body, 'toast-msg').map((n) => n.textContent);
const historyRows = (root) => byClass(root, 'history-row');

function dismissToasts() {
  for (const b of findAll(globalThis.document.body, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')) b.click();
}

const wp = (id, key, extra = {}) => ({ id, key, subject: `Subject ${key}`, project: { id: 1, name: 'P' }, status: 'In progress', status_closed: false, in_scope: true, can_log_time: true, ...extra });
const entry = (id, date, minutes, extra = {}) => ({ id, date, include: true, wp: wp(1234, 'APEX-17'), seconds: minutes * 60, minutes, hours: minutes / 60, comment: 'VS Code', activity: { id: 1, name: 'Development' },
  sources: [], warnings: [], errors: [], error_codes: [], allowed_overrides: [], ...extra });
const day = (date, extra = {}) => ({ date, tracked_minutes: 120, planned_minutes: 120, already_logged_minutes: 0, pending_ledger_minutes: 0, carry_credit_minutes: 0, cap_minutes: 510, flagged: false,
  ledger_fetch_failed: false, is_weekend: false, is_today: false, warnings: [], ...extra });
const planOf = (entries, extra = {}) => ({ plan_id: 'p_1', from: '2026-12-01', to: '2026-12-02', entries, days: [day('2026-12-01')], unassigned: { seconds: 0, by_day: {} }, unplanned: {},
  matrix: { days: ['2026-12-01'], rows: [] }, blocking_errors: [], blocking_error_codes: [], notices: [], first_push: false, settings: { round_minutes: 15 }, ...extra });
const ledgerRow = (id, status, extra = {}) => ({ id, batch_id: 'b', created_at: Date.now() / 1000 - 3 * 86400, spent_on: addDays(TODAY, -5), wp_id: 1234, wp_key: 'APEX-17', wp_subject: 'Add CSV export', project_id: 320,
  hours: 3, seconds: 10800, comment: 'VS Code', activity_id: 1, activity_name: 'Development', op_time_entry_id: status === 'created' ? 9000 + id : null, status, error: null, released_at: null,
  in_flight: false, minutes: 180, wp_link: 'https://op.example.org/work_packages/1234', entry_link: status === 'created' ? `https://op.example.org/time_entries/${9000 + id}` : null, ...extra });
const err = (status, code, message, details = {}) => ({ __status: status, json: { error: { code, message, details } } });
const spanDays = (a, b) => Math.round((Date.parse(b) - Date.parse(a)) / 86400000) + 1;

/** A fake daemon with a mutable ledger. `rows` is the live list; `routes` add or replace endpoints. */
async function mountPush({ rows = [], routes = {}, verify } = {}) {
  resetBody();
  const live = { rows };
  const calls = installFetch({
    'GET /api/settings': () => ({ push: { include_today: false, comment_detail: 'apps', min_entry_minutes: 15 } }),
    'GET /api/days': () => ({ days: [] }),
    'GET /api/pushes': () => ({ pushes: live.rows }),
    'POST /api/pushes/verify': (q, body) => {
      if (spanDays(body.from, body.to) > 400) return err(400, 'bad_range', 'the range may cover at most 400 days');
      const created = live.rows.filter((r) => r.status === 'created');
      return verify ? verify(body, created) : { from: body.from, to: body.to, checked: created.length, pushes: [], missing_in_op: [], unverified: [], needs_resolution: [] };
    },
    'GET /api/op/activities': () => ({ activities: [{ id: 1, name: 'Development' }] }),
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Push.render(container);
  await tick();
  return { container, calls, live };
}

const finish = () => {
  dismissToasts();
  Push.destroy();
};
const posts = (calls, path) => calls.filter((c) => c.method === 'POST' && c.path === path);
const listLoads = (calls) => calls.filter((c) => c.method === 'GET' && c.path === '/api/pushes').length;

// ------------------------------------------------------------------------------------------------ G5: in flight

test('G5: a row that is being sent right now offers neither Mark as created, Mark as not created nor Re-check, only a refresh', async () => {
  const { container, calls, live } = await mountPush({ rows: [ledgerRow(4, 'unknown', { in_flight: true }), ledgerRow(5, 'unknown'), ledgerRow(6, 'created')] });
  try {
    const [flying, plain, created] = historyRows(container);
    assert.equal(buttons(flying, 'Mark as created').length, 0);
    assert.equal(buttons(flying, 'Mark as not created').length, 0);
    assert.equal(buttons(flying, 'Release').length, 0);
    assert.equal(buttons(flying, 'Re-check').length, 0, 'the daemon answers push_in_progress to a recheck of a row that is in flight');
    assert.match(flying.textContent, /Being sent/);
    assert.equal(buttons(flying, 'Refresh').length, 1);
    assert.equal(buttons(plain, 'Mark as created').length, 1);
    assert.equal(buttons(plain, 'Mark as not created').length, 1);
    assert.equal(buttons(plain, 'Re-check').length, 1);
    assert.doesNotMatch(plain.textContent, /Being sent/);
    assert.equal(buttons(created, 'Release this time').length, 1);
    assert.equal(buttons(created, 'Re-check').length, 0, 'a created row has nothing to re-check');
    const before = listLoads(calls);
    live.rows[0] = { ...live.rows[0], in_flight: false }; // the push finished meanwhile
    buttons(flying, 'Refresh')[0].click();
    await tick();
    assert.equal(listLoads(calls), before + 1);
    assert.equal(buttons(historyRows(container)[0], 'Mark as created').length, 1, 'once it is no longer in flight the buttons are back');
  } finally {
    finish();
  }
});

test('G5: a 409 push_in_flight from a stale button says so, refreshes the list and sends nothing more', async () => {
  const { container, calls, live } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: {
      'POST /api/pushes/4/resolve': () => {
        live.rows[0] = { ...live.rows[0], in_flight: true }; // the send started after the list was drawn
        return err(409, 'push_in_flight', 'this entry is being sent to OpenProject right now: wait for the result before marking it');
      },
    },
  });
  try {
    buttons(container, 'Mark as not created')[0].click();
    await tick();
    buttons(dialogs()[0], 'Mark as not created')[0].click();
    await tick(30);
    assert.equal(posts(calls, '/api/pushes/4/resolve').length, 1);
    assert.ok(toasts().some((t) => /being sent/i.test(t)), `a toast explains it: ${toasts()}`);
    assert.equal(listLoads(calls), 2, 'the list was loaded again after the refusal');
    assert.match(historyRows(container)[0].textContent, /Being sent/, 'the reloaded row shows that it is in flight');
    assert.equal(buttons(container, 'Mark as not created').length, 0);
    assert.equal(dialogs().length, 0, 'no second dialog is opened for push_in_flight');
    void live;
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G5: re-check

test('G5: Re-check asks the daemon once with an empty body, disables itself meanwhile, and a created outcome settles the row', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const { container, calls, live } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: {
      'POST /api/pushes/4/recheck': async () => {
        await gate;
        live.rows[0] = { ...live.rows[0], status: 'created', op_time_entry_id: 9876, entry_link: 'https://op.example.org/time_entries/9876' };
        return { outcome: 'created', candidates: 1, push: live.rows[0] };
      },
    },
  });
  try {
    buttons(container, 'Re-check')[0].click();
    await tick();
    assert.equal(posts(calls, '/api/pushes/4/recheck').length, 1);
    assert.deepEqual(posts(calls, '/api/pushes/4/recheck')[0].body, {});
    assert.equal(buttons(container, 'Checking')[0].disabled, true, 'a second click cannot start a second lookup');
    release();
    await tick(30);
    assert.equal(posts(calls, '/api/pushes/4/recheck').length, 1);
    assert.match(historyRows(container)[0].textContent, /Created/);
    assert.match(historyRows(container)[0].textContent, /entry #9876/);
    assert.equal(buttons(container, 'Re-check').length, 0);
    assert.ok(toasts().some((t) => /marked as created/i.test(t)));
  } finally {
    finish();
  }
});

test('G5: Re-check that finds nothing or several entries changes nothing and keeps the answer next to the row', async () => {
  const answers = [{ outcome: 'not_found', candidates: 0 }, { outcome: 'ambiguous', candidates: 3 }];
  let n = 0;
  const { container } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: { 'POST /api/pushes/4/recheck': () => ({ ...answers[n++], push: ledgerRow(4, 'unknown') }) },
  });
  try {
    buttons(container, 'Re-check')[0].click();
    await tick(30);
    let text = historyRows(container)[0].textContent;
    assert.match(text, /no entry that matches/i);
    assert.match(text, /Outcome unknown/, 'the row is still unresolved');
    assert.equal(buttons(container, 'Mark as created').length, 1);
    buttons(container, 'Re-check')[0].click();
    await tick(30);
    text = historyRows(container)[0].textContent;
    assert.match(text, /3 entries match/i);
    assert.doesNotMatch(text, /no entry that matches/i, 'the new answer replaces the old one');
  } finally {
    finish();
  }
});

test('G5: Re-check errors are shown on the row: too early, OpenProject unreachable, and a row someone else settled', async () => {
  const answers = [err(409, 'push_in_progress', 'this entry may be being sent right now: try again in a few minutes'), err(502, 'op_unreachable', 'OpenProject could not be asked: check the connection and try again'),
    err(409, 'invalid_state', 'a created push has nothing to recheck')];
  let n = 0;
  const { container, calls } = await mountPush({ rows: [ledgerRow(4, 'unknown')], routes: { 'POST /api/pushes/4/recheck': () => answers[n++] } });
  try {
    buttons(container, 'Re-check')[0].click();
    await tick(30);
    assert.match(historyRows(container)[0].textContent, /try again in a few minutes/);
    buttons(container, 'Re-check')[0].click();
    await tick(30);
    assert.match(historyRows(container)[0].textContent, /could not be asked/);
    assert.doesNotMatch(historyRows(container)[0].textContent, /try again in a few minutes/);
    const before = listLoads(calls);
    buttons(container, 'Re-check')[0].click();
    await tick(30);
    assert.equal(listLoads(calls), before + 1, 'invalid_state means the list is out of date: it is reloaded');
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G5: release with a look-alike

test('G5: releasing a row that OpenProject seems to have lists the candidates and needs a second confirmation that sends acknowledge_duplicate_risk', async () => {
  const bodies = [];
  const { container, calls, live } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: {
      'POST /api/pushes/4/resolve': (q, body) => {
        bodies.push(body);
        if (body.acknowledge_duplicate_risk !== true) return err(409, 'entry_may_exist', 'OpenProject already has entries that look like this one (#9876, #9877)', { candidate_ids: [9876, 9877] });
        live.rows[0] = { ...live.rows[0], status: 'released', error: 'released although OpenProject holds look-alike entries (#9876, #9877)', released_at: 1 };
        return live.rows[0];
      },
    },
  });
  try {
    buttons(container, 'Mark as not created')[0].click();
    await tick();
    buttons(dialogs()[0], 'Mark as not created')[0].click();
    await tick(30);
    assert.deepEqual(bodies, [{ action: 'release', confirm: true }], 'the first request carries no acknowledgement');
    const dlg = dialogs()[0];
    assert.ok(dlg, 'a second dialog explains the refusal');
    assert.match(dlg.textContent, /#9876/);
    assert.match(dlg.textContent, /#9877/);
    assert.equal(buttons(dlg, 'Mark as created with entry #9876').length, 1);
    assert.equal(buttons(dlg, 'Mark as created with entry #9877').length, 1);
    assert.equal(buttons(dlg, 'Re-check').length, 1);
    assert.equal(buttons(dlg, 'Release anyway').length, 1);
    assert.equal(bodies.length, 1, 'nothing is sent until the user chooses');
    buttons(dlg, 'Release anyway')[0].click();
    await tick(30);
    assert.deepEqual(bodies[1], { action: 'release', confirm: true, acknowledge_duplicate_risk: true });
    assert.equal(bodies.length, 2);
    assert.equal(dialogs().length, 0);
    assert.match(historyRows(container)[0].textContent, /Released/);
    assert.match(historyRows(container)[0].textContent, /look-alike entries/, 'the risk that was accepted stays visible on the row');
    assert.ok(listLoads(calls) >= 2);
  } finally {
    finish();
  }
});

test('G5: from the look-alike dialog the user can link a candidate instead (no flag) or re-check', async () => {
  const bodies = [];
  const { container, calls } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: {
      'POST /api/pushes/4/resolve': (q, body) => {
        bodies.push(body);
        if (body.action === 'release') return err(409, 'entry_may_exist', 'look-alike', { candidate_ids: [9877, 9876] });
        return ledgerRow(4, 'created', { op_time_entry_id: body.op_time_entry_id });
      },
      'POST /api/pushes/4/recheck': () => ({ outcome: 'ambiguous', candidates: 2, push: ledgerRow(4, 'unknown') }),
    },
  });
  try {
    for (const choice of ['Mark as created with entry #9876', 'Re-check']) {
      buttons(container, 'Mark as not created')[0].click();
      await tick();
      buttons(dialogs()[0], 'Mark as not created')[0].click();
      await tick(30);
      const dlg = dialogs()[0];
      assert.deepEqual(findAll(dlg, (n) => n.tagName === 'LI').map((li) => /#(\d+)/.exec(li.textContent)[1]), ['9876', '9877'], 'candidates are listed in ascending order');
      buttons(dlg, choice)[0].click();
      await tick(30);
      assert.equal(dialogs().length, 0);
    }
    assert.deepEqual(bodies.filter((b) => b.action === 'confirm'), [{ action: 'confirm', confirm: true, op_time_entry_id: 9876 }], 'linking a candidate needs no acknowledgement');
    assert.equal(bodies.filter((b) => 'acknowledge_duplicate_risk' in b).length, 0);
    assert.equal(posts(calls, '/api/pushes/4/recheck').length, 1);
  } finally {
    finish();
  }
});

test('G5: candidate ids that are not plain positive integers are never listed or sent', async () => {
  const bodies = [];
  const { container } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: { 'POST /api/pushes/4/resolve': (q, body) => { bodies.push(body); return err(409, 'entry_may_exist', 'x', { candidate_ids: ['<b>1</b>', -4, 1.5, null, 9876, 9876, 2 ** 60, '77', true] }); } },
  });
  try {
    buttons(container, 'Mark as not created')[0].click();
    await tick();
    buttons(dialogs()[0], 'Mark as not created')[0].click();
    await tick(30);
    const dlg = dialogs()[0];
    assert.deepEqual(buttons(dlg, 'Mark as created with entry').map((b) => b.textContent.trim()), ['Mark as created with entry #9876']);
    assert.equal(findAll(dlg, (n) => n.tagName === 'B').length, 0);
  } finally {
    finish();
  }
});

test('G5: a 409 entry_may_exist without usable ids still asks for the second confirmation and offers no candidate', async () => {
  const { container } = await mountPush({ rows: [ledgerRow(4, 'unknown')], routes: { 'POST /api/pushes/4/resolve': () => err(409, 'entry_may_exist', 'look-alike') } });
  try {
    buttons(container, 'Mark as not created')[0].click();
    await tick();
    buttons(dialogs()[0], 'Mark as not created')[0].click();
    await tick(30);
    const dlg = dialogs()[0];
    assert.equal(buttons(dlg, 'Release anyway').length, 1);
    assert.equal(buttons(dlg, 'Mark as created with entry').length, 0);
  } finally {
    finish();
  }
});

test('G5: releasing a created row sends no acknowledgement and its refusals stay plain errors', async () => {
  const bodies = [];
  const { container } = await mountPush({
    rows: [ledgerRow(6, 'created')],
    routes: { 'POST /api/pushes/6/resolve': (q, body) => { bodies.push(body); return err(409, 'entry_still_exists', 'the entry still exists in OpenProject: delete it there first, then release'); } },
  });
  try {
    buttons(container, 'Release this time')[0].click();
    await tick();
    buttons(dialogs()[0], 'Release this time')[0].click();
    await tick(30);
    assert.deepEqual(bodies, [{ action: 'release', confirm: true }]);
    assert.equal(dialogs().length, 0);
    assert.ok(toasts().some((t) => /still exists/.test(t)));
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G5: mark as created with a mismatch

async function openMarkDialog(container, id) {
  buttons(container, 'Mark as created')[0].click();
  await tick();
  const dlg = dialogs()[0];
  const input = findAll(dlg, (n) => n.tagName === 'INPUT')[0];
  input.value = String(id);
  buttons(dlg, 'Mark as created')[0].click();
  await tick(30);
}

test('G5: confirming an entry that differs explains what differs and needs a second confirmation that sends acknowledge_mismatch', async () => {
  const bodies = [];
  const { container, live } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: {
      'POST /api/pushes/4/resolve': (q, body) => {
        bodies.push(body);
        if (body.acknowledge_mismatch !== true) return err(409, 'entry_mismatch', 'that OpenProject entry does not look like this push (day, minutes differ)', { mismatch: ['day', 'minutes'] });
        live.rows[0] = { ...live.rows[0], status: 'created', op_time_entry_id: body.op_time_entry_id, error: 'marked as created although the OpenProject entry differs (day, minutes)' };
        return live.rows[0];
      },
    },
  });
  try {
    await openMarkDialog(container, 7777);
    assert.deepEqual(bodies, [{ action: 'confirm', confirm: true, op_time_entry_id: 7777 }], 'the first request carries no acknowledgement');
    assert.equal(dialogs().length, 1, 'the first dialog was replaced by the explanation');
    const dlg = dialogs()[0];
    assert.match(dlg.textContent, /#7777/);
    assert.match(dlg.textContent, /The day and the minutes differ from what was sent/);
    assert.doesNotMatch(dlg.textContent, /work package|owner/, 'only what the daemon listed');
    assert.equal(buttons(dlg, 'Enter another id').length, 1);
    buttons(dlg, 'Mark as created anyway')[0].click();
    await tick(30);
    assert.deepEqual(bodies[1], { action: 'confirm', confirm: true, op_time_entry_id: 7777, acknowledge_mismatch: true });
    assert.equal(bodies.length, 2);
    assert.equal(dialogs().length, 0);
    assert.match(historyRows(container)[0].textContent, /Created/);
    assert.match(historyRows(container)[0].textContent, /entry differs/, 'the accepted mismatch stays visible on the row');
  } finally {
    finish();
  }
});

test('G5: after a mismatch the user can go back and enter another id; unknown mismatch words are not echoed', async () => {
  const bodies = [];
  const { container } = await mountPush({
    rows: [ledgerRow(4, 'unknown')],
    routes: { 'POST /api/pushes/4/resolve': (q, body) => { bodies.push(body); return err(409, 'entry_mismatch', 'differs', { mismatch: ['owner', '<img src=x>', 'owner', 7] }); } },
  });
  try {
    await openMarkDialog(container, 7777);
    const dlg = dialogs()[0];
    assert.match(dlg.textContent, /owner/);
    assert.doesNotMatch(dlg.textContent, /img/);
    buttons(dlg, 'Enter another id')[0].click();
    await tick();
    assert.equal(dialogs().length, 1);
    assert.equal(findAll(dialogs()[0], (n) => n.tagName === 'INPUT').length, 1, 'the id form is back');
    assert.equal(bodies.length, 1, 'going back sends nothing');
    assert.equal(bodies.filter((b) => b.acknowledge_mismatch).length, 0);
  } finally {
    finish();
  }
});

test('G5: confirming with a row that turned out to be in flight closes the dialog, says so and reloads', async () => {
  const { container, calls } = await mountPush({ rows: [ledgerRow(4, 'unknown')], routes: { 'POST /api/pushes/4/resolve': () => err(409, 'push_in_flight', 'this entry is being sent right now') } });
  try {
    const before = listLoads(calls);
    await openMarkDialog(container, 7777);
    assert.equal(dialogs().length, 0);
    assert.ok(toasts().some((t) => /being sent/i.test(t)));
    assert.ok(listLoads(calls) > before);
  } finally {
    finish();
  }
});

test('G5: other confirm refusals keep the id dialog open so the id can be corrected', async () => {
  const { container } = await mountPush({ rows: [ledgerRow(4, 'unknown')], routes: { 'POST /api/pushes/4/resolve': () => err(409, 'entry_not_found', 'OpenProject has no time entry with that id') } });
  try {
    await openMarkDialog(container, 7777);
    assert.equal(dialogs().length, 1);
    assert.ok(toasts().some((t) => /no time entry with that id/.test(t)));
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G5: carried-over items and credit

test('G5: the preview lists the carried-over items and explains the day credit', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60)], {
    days: [day('2026-12-01', { carry_credit_minutes: 7 }), day('2026-12-02', { tracked_minutes: 10, planned_minutes: 0 })],
    unplanned: { small_s: 600, weekend_s: 0, blocked_s: 0, excluded_s: 0, dismissed_s: 0, today_s: 0, small_items: [{ date: '2026-12-02', wp_id: 1234, seconds: 420 }, { date: '2026-12-01', wp_id: 1301, seconds: 180 }] },
  });
  const { container } = await mountPush({ routes: { 'POST /api/push/preview': () => plan } });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    const panel = byClass(container, 'carried')[0];
    assert.ok(panel, 'a carried-over panel is shown');
    const items = findAll(panel, (n) => n.tagName === 'LI').map((li) => li.textContent);
    assert.equal(items.length, 2);
    assert.match(items[0], /Tue 1 Dec/, 'oldest first');
    assert.match(items[0], /1301/);
    assert.match(items[0], /3m/);
    assert.match(items[1], /Wed 2 Dec/);
    assert.match(items[1], /APEX-17/, 'a work package that has an entry is named by its key');
    assert.match(items[1], /7m/);
    assert.match(panel.textContent, /10m/, 'the total');
    const first = byClass(container, 'day-panel')[0];
    assert.match(first.textContent, /rounded up by 7m/);
    assert.match(first.textContent, /already taken off/);
    assert.doesNotMatch(byClass(container, 'day-panel')[1].textContent, /rounded up/, 'a day without credit says nothing');
  } finally {
    finish();
  }
});

test('G5: without carried-over items or credit nothing extra is shown, and malformed items are ignored', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60)], { unplanned: { small_s: 0, small_items: [{ date: 'x', wp_id: 1, seconds: 5 }, null, { date: '2026-12-01', wp_id: 'a', seconds: 5 }, { date: '2026-12-01', wp_id: 3, seconds: -1 }] } });
  const { container } = await mountPush({ routes: { 'POST /api/push/preview': () => plan } });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    assert.equal(byClass(container, 'carried').length, 0);
    assert.doesNotMatch(container.textContent, /rounded up/);
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G9

const tileText = (container, label) => byClass(container, 'tile').find((t) => t.textContent.startsWith(label));
const assignLinks = (container) => findAll(container, (n) => n.tagName === 'A' && (n.getAttribute('href') || '').startsWith('#/assign'));

for (const [seconds, perDay] of [[4, 1], [59, 59], [0, 0]]) {
  test(`G9: ${seconds} s of unassigned time is not offered for assignment`, async () => {
    const plan = planOf([entry('e1', '2026-12-01', 60)], { unassigned: { seconds, by_day: seconds ? { '2026-12-01': perDay } : {} } });
    const { container } = await mountPush({ routes: { 'POST /api/push/preview': () => plan } });
    try {
      buttons(container, 'Preview hours')[0].click();
      await tick();
      assert.equal(tileText(container, 'Unassigned'), undefined, 'no Unassigned tile');
      assert.equal(assignLinks(container).length, 0, 'no Assign link anywhere');
      assert.ok(tileText(container, 'Entries to send'), 'the other tiles are still there');
    } finally {
      finish();
    }
  });
}

test('G9: real unassigned time stays visible and linked, a sub-minute day inside it gets no link of its own', async () => {
  const plan = planOf([entry('e1', '2026-12-01', 60), entry('e2', '2026-12-02', 60, { wp: wp(1301, 'APEX-18') })], {
    days: [day('2026-12-01'), day('2026-12-02'), day('2026-12-03', { tracked_minutes: 1, planned_minutes: 0 })],
    unassigned: { seconds: 4800 + 59 + 60, by_day: { '2026-12-01': 4800, '2026-12-02': 59, '2026-12-03': 60 } },
  });
  const { container } = await mountPush({ routes: { 'POST /api/push/preview': () => plan } });
  try {
    buttons(container, 'Preview hours')[0].click();
    await tick();
    const tile = tileText(container, 'Unassigned');
    assert.ok(tile, 'the tile is shown');
    assert.match(tile.textContent, /1h 22m/);
    const links = assignLinks(container).map((a) => [a.textContent, a.getAttribute('href')]);
    assert.deepEqual(links.map((l) => l[0]).filter((t) => /unassigned on/.test(t)), ['Assign 1h 20m unassigned on Tue', 'Assign 1m unassigned on Thu'], 'exactly 60 s is real; 59 s is not');
    assert.ok(links.some(([, href]) => href === '#/assign?from=2026-12-01&to=2026-12-02'));
  } finally {
    finish();
  }
});

// ------------------------------------------------------------------------------------------------ G3

test('G3: a ledger whose oldest created push is older than 31 days is verified over its whole span and flags what is missing', async () => {
  const old = ledgerRow(1, 'created', { spent_on: addDays(TODAY, -45) });
  const recent = ledgerRow(2, 'created', { spent_on: addDays(TODAY, -3) });
  const { container, calls } = await mountPush({
    rows: [recent, old],
    verify: (body) => ({ from: body.from, to: body.to, checked: 2, pushes: [], missing_in_op: [1], unverified: [], needs_resolution: [] }),
  });
  try {
    const sent = posts(calls, '/api/pushes/verify');
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].body, { from: addDays(TODAY, -45), to: TODAY });
    assert.doesNotMatch(container.textContent, /Could not verify/, 'a 46 day range is accepted by the daemon');
    assert.match(container.textContent, /1 entry is missing in OpenProject/);
    assert.equal(byClass(container, 'badge-error').filter((b) => /Missing in OpenProject/.test(b.textContent)).length, 1);
    const oldRow = historyRows(container).find((r) => /Missing in OpenProject/.test(r.textContent));
    assert.ok(oldRow);
    assert.match(oldRow.textContent, /entry #9001/);
  } finally {
    finish();
  }
});

test('G3: a push older than 400 days is clamped to the daemon limit and the message says it was not checked', async () => {
  const ancient = ledgerRow(1, 'created', { spent_on: addDays(TODAY, -500) });
  const recent = ledgerRow(2, 'created', { spent_on: addDays(TODAY, -3) });
  const { container, calls } = await mountPush({ rows: [recent, ancient] });
  try {
    const sent = posts(calls, '/api/pushes/verify');
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].body, { from: addDays(TODAY, -399), to: TODAY }, 'exactly 400 days inclusive');
    assert.doesNotMatch(container.textContent, /Could not verify/);
    assert.match(container.textContent, /all 1 created entry exists/);
    assert.match(container.textContent, /1 older than 400 days was not checked/);
  } finally {
    finish();
  }
});

test('G3: entries the daemon could not look up are reported instead of being counted as verified', async () => {
  const rows = [ledgerRow(1, 'created'), ledgerRow(2, 'created'), ledgerRow(3, 'created')];
  const { container } = await mountPush({ rows, verify: (body) => ({ from: body.from, to: body.to, checked: 3, pushes: [], missing_in_op: [], unverified: [2], needs_resolution: [] }) });
  try {
    assert.match(container.textContent, /all 2 created entries exist/);
    assert.match(container.textContent, /1 could not be checked/);
  } finally {
    finish();
  }
});

test('G3: a ledger without created rows makes no verify request', async () => {
  const { calls } = await mountPush({ rows: [ledgerRow(4, 'unknown'), ledgerRow(5, 'released')] });
  try {
    assert.equal(posts(calls, '/api/pushes/verify').length, 0);
  } finally {
    finish();
  }
});

test('G3: a refused verify is shown as a warning that the audit did not run, not as success', async () => {
  const { container } = await mountPush({ rows: [ledgerRow(1, 'created')], routes: { 'POST /api/pushes/verify': () => err(400, 'bad_range', 'the range may cover at most 31 days') } });
  try {
    assert.match(container.textContent, /Could not verify: the range may cover at most 31 days/);
    assert.doesNotMatch(container.textContent, /created entr(y|ies) exists?/);
  } finally {
    finish();
  }
});
