// Pure logic of the Push view: the client-side mirror of the daemon's checks, edit carry-over after a re-preview,
// the execute body, verify parsing and the date range rules. The daemon repeats every check; these tests pin the
// mirror so that the Send button is never enabled for a plan the daemon would refuse for a reason we can see.
// Run: node --test tests/js/ui-push.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { installDom } from './ui-dom-stub.mjs';

const dom = installDom();
test.after(() => dom.restore());
const P = await import('../../kiply/web/views/push.js');
const { addDays: P_addDays } = await import('../../kiply/web/ui.js');

// --- fixtures shaped like pushplan._public_plan -------------------------------------------------------------
const wp = (id, key, extra = {}) => ({ id, key, subject: `Subject ${key}`, project: { id: 1, name: 'P' }, status: 'In progress', status_closed: false, in_scope: true, can_log_time: true, ...extra });
function entry(id, date, minutes, extra = {}) {
  return { id, date, include: true, wp: wp(1234, 'APEX-17'), minutes, comment: 'VS Code', comment_origin: 'generated', activity: { id: 1, name: 'Development' },
    warnings: [], errors: [], error_codes: [], allowed_overrides: [], ...extra };
}
const day = (date, extra = {}) => ({ date, cap_minutes: 510, already_logged_minutes: 0, pending_ledger_minutes: 0, flagged: false, ledger_fetch_failed: false, ...extra });
const plan = (entries, days, extra = {}) => ({ plan_id: 'p_1', entries, days, blocking_errors: [], blocking_error_codes: [], notices: [], first_push: false, ...extra });
const editsOf = (p) => new Map(p.entries.map((e) => [e.id, P.initialEdit(e)]));

test('entryKey is (date, work package, activity)', () => {
  assert.equal(P.entryKey(entry('e1', '2026-12-01', 30)), '2026-12-01|1234|1');
  assert.equal(P.entryKey({ date: 'd', wp: { id: 5 }, activity: null }), 'd|5|');
});

test('msgOf accepts strings and the plausible object shapes', () => {
  assert.equal(P.msgOf('plain'), 'plain');
  assert.equal(P.msgOf({ message: 'm', code: 'c' }), 'm');
  assert.equal(P.msgOf({ text: 't' }), 't');
  assert.equal(P.msgOf({ code: 'only_code' }), 'only_code');
  assert.equal(P.msgOf(null), '');
  assert.equal(P.msgOf(5), '');
});

test('errorOverride: the daemon error code decides, wording is only a fallback', () => {
  assert.equal(P.errorOverride('x', 'out_of_scope'), 'scope');
  assert.equal(P.errorOverride('x', 'log_permission_unknown'), 'scope');
  assert.equal(P.errorOverride('x', 'weekend'), 'weekend');
  assert.equal(P.errorOverride('x', 'over_cap'), 'cap');
  for (const code of ['cannot_log_time', 'scope_unverified', 'wp_not_found', 'cannot_verify_hours', 'activity_required', 'future_date', 'min_entry', 'activity_unverified']) {
    assert.equal(P.errorOverride('Work package is outside the allowed project scope', code), null, `${code} has no override even when the text says scope`);
  }
  assert.equal(P.errorOverride({ code: 'over_cap', message: 'm' }), 'cap', 'the code inside an object works too');
  // fallback on wording when no code arrives
  assert.equal(P.errorOverride('Work package is outside the allowed project scope'), 'scope');
  assert.equal(P.errorOverride('Weekend day: logging time on weekends is blocked'), 'weekend');
  assert.equal(P.errorOverride('Over the daily cap of 8h30 by 1h15'), 'cap');
  assert.equal(P.errorOverride('Cannot verify the project scope: OpenProject could not be reached'), null);
  assert.equal(P.errorOverride('Time cannot be logged on this work package: your role does not allow it'), null);
  assert.equal(P.errorOverride('Work package not found or not visible in OpenProject'), null, '"OpenProject" is not "project scope"');
  assert.equal(P.errorOverride('Something unrecognised'), null);
  assert.equal(P.errorOverride(''), null);
});

test('isLanguageWarning', () => {
  assert.equal(P.isLanguageWarning('The comment does not look English: OpenProject text must be English'), true);
  assert.equal(P.isLanguageWarning({ code: 'language_ack', message: 'x' }), true);
  assert.equal(P.isLanguageWarning('WP is closed in OpenProject'), false);
  assert.equal(P.isLanguageWarning(null), false);
});

test('heatBucket maps minutes onto 7 steps and nothing for empty cells', () => {
  assert.equal(P.heatBucket(0, 100), null);
  assert.equal(P.heatBucket(10, 0), null);
  assert.equal(P.heatBucket(NaN, 100), null);
  assert.equal(P.heatBucket(1, 700), 0);
  assert.equal(P.heatBucket(100, 100), 6);
  assert.equal(P.heatBucket(500, 100), 6, 'never above the last bucket');
  const buckets = [10, 30, 50, 70, 90, 100].map((m) => P.heatBucket(m, 100));
  assert.deepEqual([...buckets].sort((a, b) => a - b), buckets, 'monotonic');
});

test('fitToCap: untouched when it fits, otherwise multiples of 15 that sum to the room left', () => {
  const items = [{ id: 'a', minutes: 225 }, { id: 'b', minutes: 30 }, { id: 'c', minutes: 30 }, { id: 'd', minutes: 90 }];
  assert.deepEqual(P.fitToCap(items, 400), { a: 225, b: 30, c: 30, d: 90 });
  assert.deepEqual(P.fitToCap(items, 385), { a: 225, b: 30, c: 30, d: 90 }, 'exactly the total fits');
  const fit = P.fitToCap(items, 300);
  assert.equal(Object.values(fit).reduce((x, y) => x + y, 0), 300);
  for (const v of Object.values(fit)) assert.equal(v % 15, 0);
  for (const i of items) assert.ok(fit[i.id] <= i.minutes, 'never grows an entry');
  const odd = P.fitToCap(items, 307);
  assert.equal(Object.values(odd).reduce((x, y) => x + y, 0), 300, 'rounds the room down to the quantum');
  assert.deepEqual(P.fitToCap(items, 0), { a: 0, b: 0, c: 0, d: 0 });
  assert.deepEqual(P.fitToCap(items, -20), { a: 0, b: 0, c: 0, d: 0 });
  const tiny = P.fitToCap([{ id: 'a', minutes: 60 }, { id: 'b', minutes: 60 }], 7);
  assert.equal(tiny.a + tiny.b, 7, 'with less than one quantum of room it falls back to single minutes');
  assert.deepEqual(P.fitToCap([], 100), {});
});

test('initialEdit copies what the preview proposes and nothing else', () => {
  const ed = P.initialEdit(entry('e1', '2026-12-01', 45, { comment: 'Hello', include: false, activity: null }));
  assert.deepEqual({ ...ed, overrides: [...ed.overrides] }, { include: false, minutes: 45, comment: 'Hello', commentEdited: false, activityId: null, overrides: [], ackLanguage: false });
  assert.equal(P.initialEdit({ ...entry('e', 'd', 1), comment: null }).comment, '');
});

test('edits survive a re-preview, matched by (date, work package, activity)', () => {
  const p1 = plan([entry('e1', '2026-12-01', 120), entry('e2', '2026-12-01', 60, { wp: wp(1522, 'HB-9'), activity: null }), entry('e3', '2026-12-02', 30)], [day('2026-12-01'), day('2026-12-02')]);
  const edits = editsOf(p1);
  edits.get('e1').minutes = 90;
  edits.get('e1').comment = 'Edited by hand';
  edits.get('e1').commentEdited = true;
  edits.get('e1').overrides.add('cap');
  edits.get('e2').activityId = 3; // the user chose an activity for the entry that had none
  edits.get('e3').include = false;
  const saved = P.snapshotEdits(p1, edits);

  // the new plan has fresh ids and a regenerated comment; one entry changed its minutes underneath
  const p2 = plan([entry('n1', '2026-12-01', 125, { comment: 'regenerated' }), entry('n2', '2026-12-01', 60, { wp: wp(1522, 'HB-9'), activity: null }), entry('n3', '2026-12-02', 30),
    entry('n4', '2026-12-03', 15)], [day('2026-12-01'), day('2026-12-02'), day('2026-12-03')]);
  const { edits: next, reapplied } = P.reapplyEdits(p2.entries, saved);
  assert.equal(reapplied, 3);
  assert.equal(next.get('n1').minutes, 90, 'the user-edited minutes win over the new proposal');
  assert.equal(next.get('n1').comment, 'Edited by hand');
  assert.equal(next.get('n1').commentEdited, true);
  assert.deepEqual([...next.get('n1').overrides], ['cap']);
  assert.equal(next.get('n2').activityId, 3, 'an activity chosen for an entry without one is carried over');
  assert.equal(next.get('n3').include, false);
  assert.equal(next.get('n4').minutes, 15, 'a brand new entry keeps the daemon proposal');
  assert.equal(next.get('n4').commentEdited, false);
  const noEdit = P.reapplyEdits([entry('x1', '2026-12-01', 120, { comment: 'fresh' })], new Map());
  assert.equal(noEdit.reapplied, 0);
  assert.equal(noEdit.edits.get('x1').comment, 'fresh');
});

test('a comment the user did not touch is regenerated, not frozen', () => {
  const p1 = plan([entry('e1', '2026-12-01', 60, { comment: 'old' })], [day('2026-12-01')]);
  const edits = editsOf(p1);
  edits.get('e1').minutes = 45;
  const { edits: next } = P.reapplyEdits([entry('n1', '2026-12-01', 60, { comment: 'new generated' })], P.snapshotEdits(p1, edits));
  assert.equal(next.get('n1').comment, 'new generated');
  assert.equal(next.get('n1').minutes, 45);
});

test('evaluatePlan: a clean plan can be sent', () => {
  const p = plan([entry('e1', '2026-12-01', 120), entry('e2', '2026-12-01', 60)], [day('2026-12-01')]);
  const ev = P.evaluatePlan(p, editsOf(p));
  assert.deepEqual(ev.blockers, []);
  assert.equal(ev.includedCount, 2);
  assert.equal(ev.includedMinutes, 180);
  assert.deepEqual({ planned: ev.days['2026-12-01'].planned, avail: ev.days['2026-12-01'].avail, over: ev.days['2026-12-01'].over, remaining: ev.days['2026-12-01'].remaining }, { planned: 180, avail: 510, over: 0, remaining: 330 });
});

test('evaluatePlan: the cap is recomputed from the EDITED minutes, ledger and pending minutes included', () => {
  // The daemon's already_logged_minutes already contains the pending rows: 60 in OpenProject + 30 pending = 90.
  const d = day('2026-12-01', { already_logged_minutes: 90, pending_ledger_minutes: 30 });
  const p = plan([entry('e1', '2026-12-01', 300, { errors: ['Over the daily cap of 8h30 by 0h30'], error_codes: ['over_cap'], allowed_overrides: ['cap'] }), entry('e2', '2026-12-01', 150)], [d]);
  const edits = editsOf(p);
  let ev = P.evaluatePlan(p, edits);
  assert.equal(ev.days['2026-12-01'].avail, 420);
  assert.equal(ev.days['2026-12-01'].over, 30);
  assert.ok(ev.blockers.some((b) => /over the daily cap by 30m/.test(b)));
  edits.get('e1').minutes = 270; // fitted by the user: the stale server error disappears
  ev = P.evaluatePlan(p, edits);
  assert.deepEqual(ev.blockers, []);
  edits.get('e1').minutes = 300;
  edits.get('e1').overrides.add('cap');
  edits.get('e2').overrides.add('cap');
  ev = P.evaluatePlan(p, edits);
  assert.deepEqual(ev.blockers, [], 'ticking the cap override clears the cap blocker');
  assert.ok(ev.entries.e1.messages.some((m) => m.kind === 'override'));
  edits.get('e2').include = false;
  edits.get('e1').overrides.clear();
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, [], 'unticking the second entry brings the day back under the cap');
  edits.get('e1').minutes = 450;
  ev = P.evaluatePlan(p, edits);
  assert.ok(ev.blockers.some((b) => /daily cap by 30m/.test(b)), 'the first entry alone, raised by hand, is over again');
});

test('evaluatePlan: pending ledger minutes are part of already_logged_minutes and are not subtracted twice', () => {
  const p = plan([entry('e1', '2026-12-01', 60)], [day('2026-12-01', { already_logged_minutes: 60, pending_ledger_minutes: 60 })]);
  const info = P.evaluatePlan(p, editsOf(p)).days['2026-12-01'];
  assert.deepEqual({ avail: info.avail, over: info.over, remaining: info.remaining }, { avail: 450, over: 0, remaining: 390 });
  const tight = plan([entry('e1', '2026-12-01', 450)], [day('2026-12-01', { already_logged_minutes: 60, pending_ledger_minutes: 60 })]);
  assert.equal(P.evaluatePlan(tight, editsOf(tight)).days['2026-12-01'].over, 0, 'exactly the room that is left fits');
});

test('evaluatePlan: ledger fetch failure blocks everything on that day', () => {
  const p = plan([entry('e1', '2026-12-01', 60)], [day('2026-12-01', { ledger_fetch_failed: true })]);
  const ev = P.evaluatePlan(p, editsOf(p));
  assert.ok(ev.blockers.some((b) => /Cannot verify the hours already logged/.test(b)));
  assert.equal(ev.days['2026-12-01'].ledgerFailed, true);
  assert.equal(ev.days['2026-12-01'].over, 0);
  const edits = editsOf(p);
  edits.get('e1').include = false;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, [], 'nothing included, nothing to block');
});

test('evaluatePlan: a flagged day needs its confirmation, and only when something is included', () => {
  const p = plan([entry('e1', '2026-12-01', 60)], [day('2026-12-01', { flagged: true, flag_reason: 'Company closure' })]);
  const edits = editsOf(p);
  assert.ok(P.evaluatePlan(p, edits).blockers.some((b) => /Confirm that Tue 1 Dec is a normal working day/.test(b)));
  assert.deepEqual(P.evaluatePlan(p, edits, new Set(['2026-12-01'])).blockers, []);
  edits.get('e1').include = false;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
});

test('evaluatePlan: out-of-scope and weekend entries need their explicit override', () => {
  const scope = entry('e1', '2026-12-01', 60, { wp: wp(5001, 'CUST-1', { in_scope: false }), errors: ['Work package is outside the allowed project scope'], error_codes: ['out_of_scope'], allowed_overrides: ['scope', 'cap'] });
  const wk = entry('e2', '2026-12-05', 60, { include: false, errors: ['Weekend day: logging time on weekends is blocked'], error_codes: ['weekend'], allowed_overrides: ['weekend', 'cap'] });
  const p = plan([scope, wk], [day('2026-12-01'), day('2026-12-05')]);
  const edits = editsOf(p);
  let ev = P.evaluatePlan(p, edits);
  assert.ok(ev.blockers.some((b) => /CUST-1.*outside the allowed project scope/.test(b)));
  assert.ok(ev.entries.e1.offered.has('scope'));
  edits.get('e1').overrides.add('scope');
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
  edits.get('e2').include = true;
  ev = P.evaluatePlan(p, edits);
  assert.ok(ev.blockers.some((b) => /weekends is blocked/.test(b)));
  edits.get('e2').overrides.add('weekend');
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
});

test('evaluatePlan: an override the daemon did not offer does not clear the error', () => {
  const e = entry('e1', '2026-12-01', 60, { errors: ['Work package is outside the allowed project scope'], error_codes: ['out_of_scope'], allowed_overrides: [] });
  const p = plan([e], [day('2026-12-01')]);
  const edits = editsOf(p);
  edits.get('e1').overrides.add('scope');
  assert.ok(P.evaluatePlan(p, edits).blockers.length > 0);
});

test('evaluatePlan: errors without an override always block, whatever the text says', () => {
  for (const [code, message] of [['cannot_log_time', 'Time cannot be logged on this work package: your role does not allow it'], ['scope_unverified', 'Cannot verify the project scope: OpenProject could not be reached'],
    ['wp_not_found', 'Work package not found or not visible in OpenProject'], ['future_date', 'Time cannot be logged for a future date']]) {
    const p = plan([entry('e1', '2026-12-01', 60, { errors: [message], error_codes: [code], allowed_overrides: ['scope', 'weekend', 'cap'] })], [day('2026-12-01')]);
    const edits = editsOf(p);
    for (const o of ['scope', 'weekend', 'cap']) edits.get('e1').overrides.add(o);
    assert.ok(P.evaluatePlan(p, edits).blockers.some((b) => b.includes(message)), `${code} blocks even with every override ticked`);
  }
});

test('evaluatePlan: the activity is required, and a stale daemon error disappears once one is chosen', () => {
  const e = entry('e1', '2026-12-01', 60, { activity: null, errors: ['An activity is required'], error_codes: ['activity_required'] });
  const p = plan([e], [day('2026-12-01')]);
  const edits = editsOf(p);
  assert.ok(P.evaluatePlan(p, edits).blockers.some((b) => /Choose an activity/.test(b)));
  assert.equal(P.evaluatePlan(p, edits).blockers.filter((b) => /activity/i.test(b)).length >= 1, true);
  edits.get('e1').activityId = 3;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
  // an activity the daemon said was not enabled stays an error until the user picks another one
  const bad = entry('e2', '2026-12-01', 60, { activity: { id: 9, name: 'Gone' }, errors: ['This activity is not enabled for this work package'], error_codes: ['activity_invalid'] });
  const p2 = plan([bad], [day('2026-12-01')]);
  const edits2 = editsOf(p2);
  assert.ok(P.evaluatePlan(p2, edits2).blockers.length > 0);
  edits2.get('e2').activityId = 1;
  assert.deepEqual(P.evaluatePlan(p2, edits2).blockers, []);
});

test('evaluatePlan: minutes must be a whole number of 1 to 1440, and respect the minimum entry', () => {
  const p = plan([entry('e1', '2026-12-01', 60)], [day('2026-12-01')]);
  const edits = editsOf(p);
  for (const bad of [0, -5, 1441, 1.5, NaN, '60', null, undefined]) {
    edits.get('e1').minutes = bad;
    const ev = P.evaluatePlan(p, edits);
    assert.ok(ev.blockers.some((b) => /Minutes must be a whole number/.test(b)), `minutes=${String(bad)}`);
    assert.equal(ev.includedMinutes, 0, 'invalid minutes never count towards the total');
  }
  for (const good of [1, 60, 1440]) {
    edits.get('e1').minutes = good;
    assert.ok(!P.evaluatePlan(p, edits, new Set(), { minEntryMinutes: 0 }).blockers.some((b) => /Minutes must/.test(b)), String(good));
  }
  edits.get('e1').minutes = 10;
  assert.ok(P.evaluatePlan(p, edits, new Set(), { minEntryMinutes: 15 }).blockers.some((b) => /smallest entry of 15m/.test(b)));
  assert.ok(!P.evaluatePlan(p, edits, new Set(), { minEntryMinutes: 10 }).blockers.some((b) => /smallest entry/.test(b)));
});

test('evaluatePlan: a comment that does not look English needs a tick', () => {
  const p = plan([entry('e1', '2026-12-01', 60, { comment: 'Weekly sync', comment_origin: 'rule' })], [day('2026-12-01')]);
  const edits = editsOf(p);
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
  edits.get('e1').comment = 'Revisión de la tarea del proyecto';
  edits.get('e1').commentEdited = true;
  let ev = P.evaluatePlan(p, edits);
  assert.ok(ev.blockers.some((b) => /does not look English/.test(b)));
  assert.equal(ev.entries.e1.needsAck, true);
  edits.get('e1').ackLanguage = true;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
  // the daemon warns about a rule comment that is not English: the tick is needed without any edit
  const w = plan([entry('e2', '2026-12-01', 60, { warnings: ['The comment does not look English: OpenProject text must be English'], comment: 'Reunión' })], [day('2026-12-01')]);
  ev = P.evaluatePlan(w, editsOf(w));
  assert.equal(ev.entries.e2.needsAck, true);
  assert.ok(ev.blockers.length > 0);
});

test('evaluatePlan: the first push is limited to one entry', () => {
  const p = plan([entry('e1', '2026-12-01', 60), entry('e2', '2026-12-01', 30)], [day('2026-12-01')], { first_push: true });
  const edits = editsOf(p);
  assert.ok(P.evaluatePlan(p, edits).blockers.includes(P.FIRST_PUSH_TEXT));
  edits.get('e2').include = false;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
  const later = plan(p.entries, p.days, { first_push: false });
  assert.deepEqual(P.evaluatePlan(later, editsOf(later)).blockers, []);
});

test('evaluatePlan: plan-level blocking errors count, except the cap ones the edits can fix', () => {
  const p = plan([entry('e1', '2026-12-01', 60)], [day('2026-12-01')], { blocking_errors: ['2026-12-01 is over the daily cap by 10 min', 'OpenProject scope could not be verified'], blocking_error_codes: ['over_cap', 'scope_unverified'] });
  const ev = P.evaluatePlan(p, editsOf(p));
  assert.deepEqual(ev.blockers, ['OpenProject scope could not be verified']);
});

// --- plan-level blockers follow the ticks: SPEC 8.8 says unticked entries never contribute blocking errors ---------
const CANNOT_LOG = 'Time cannot be logged on this work package: your role does not allow it';
const CANNOT_VERIFY = 'Cannot verify hours already logged in OpenProject';
/** An entry on a work package the user may not log time on, as pushplan reports it (entry error + plan-level blocker). */
const viewOnly = (id, date, minutes = 60) => entry(id, date, minutes, { wp: wp(2002, 'APEX-99', { can_log_time: false }), errors: [CANNOT_LOG], error_codes: ['cannot_log_time'] });
const viewOnlyBlocker = (date) => `${date} · #2002: ${CANNOT_LOG}`;

test('evaluatePlan: unticking the entry that cannot be logged clears its plan-level blocker (OPS-03)', () => {
  const p = plan([viewOnly('e1', '2026-12-01'), entry('e2', '2026-12-01', 30)], [day('2026-12-01')],
    { blocking_errors: [viewOnlyBlocker('2026-12-01')], blocking_error_codes: ['cannot_log_time'] });
  const edits = editsOf(p);
  let ev = P.evaluatePlan(p, edits);
  assert.ok(ev.blockers.includes(viewOnlyBlocker('2026-12-01')), 'ticked: the plan-level blocker stands');
  assert.ok(ev.entries.e1.blockers.length > 0, 'ticked: the entry shows its own error too');
  edits.get('e1').include = false;
  ev = P.evaluatePlan(p, edits);
  assert.deepEqual(ev.blockers, [], 'the rest of the plan can be sent');
  assert.equal(ev.includedCount, 1);
  assert.equal(ev.includedMinutes, 30);
  edits.get('e1').include = true;
  assert.ok(P.evaluatePlan(p, edits).blockers.length > 0, 'ticking it again brings the blocker back');
});

test('evaluatePlan: a plan-level blocker stays while another ticked entry carries the same problem', () => {
  const p = plan([viewOnly('e1', '2026-12-01'), viewOnly('e2', '2026-12-02'), entry('e3', '2026-12-02', 30)], [day('2026-12-01'), day('2026-12-02')],
    { blocking_errors: [viewOnlyBlocker('2026-12-01'), viewOnlyBlocker('2026-12-02')], blocking_error_codes: ['cannot_log_time', 'cannot_log_time'] });
  const edits = editsOf(p);
  edits.get('e1').include = false;
  assert.ok(P.evaluatePlan(p, edits).blockers.length > 0, 'e2 is still ticked and cannot be logged');
  edits.get('e2').include = false;
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
});

test('evaluatePlan: a day-level blocker (cannot verify the hours) goes away when nothing of that day is ticked', () => {
  const failed = (id, date) => entry(id, date, 60, { errors: [CANNOT_VERIFY], error_codes: ['cannot_verify_hours'] });
  const p = plan([failed('e1', '2026-12-01'), entry('e2', '2026-12-02', 30)], [day('2026-12-01', { ledger_fetch_failed: true }), day('2026-12-02')],
    { blocking_errors: ['2026-12-01: cannot verify the hours already logged in OpenProject'], blocking_error_codes: ['cannot_verify_hours'] });
  const edits = editsOf(p);
  assert.ok(P.evaluatePlan(p, edits).blockers.length > 0, 'ticked: cannot be sent');
  edits.get('e1').include = false;
  const ev = P.evaluatePlan(p, edits);
  assert.deepEqual(ev.blockers, [], 'the other day is fine and this one has nothing ticked');
  assert.equal(ev.includedCount, 1);
});

test('evaluatePlan: a plan-level blocker nothing in the plan can be traced to still blocks, ticked or not (fail closed)', () => {
  const p = plan([entry('e1', '2026-12-01', 60), entry('e2', '2026-12-01', 30)], [day('2026-12-01')],
    { blocking_errors: ['OpenProject scope could not be verified', 'Something the daemon did not give a code for'], blocking_error_codes: ['scope_unverified', ''] });
  const edits = editsOf(p);
  assert.equal(P.evaluatePlan(p, edits).blockers.length, 2);
  edits.get('e1').include = false;
  assert.equal(P.evaluatePlan(p, edits).blockers.length, 2, 'no entry carries these codes: unticking cannot clear them');
  edits.get('e2').include = false;
  assert.equal(P.evaluatePlan(p, edits).blockers.length, 2);
  const objects = plan([viewOnly('e1', '2026-12-01'), entry('e2', '2026-12-01', 30)], [day('2026-12-01')],
    { blocking_errors: [{ code: 'cannot_log_time', message: viewOnlyBlocker('2026-12-01') }], blocking_error_codes: [] });
  const oe = editsOf(objects);
  assert.ok(P.evaluatePlan(objects, oe).blockers.includes(viewOnlyBlocker('2026-12-01')));
  oe.get('e1').include = false;
  assert.deepEqual(P.evaluatePlan(objects, oe).blockers, [], 'the object form of a blocker follows the ticks as well');
});

test('firstPushCandidate: an entry that cannot be logged does not stop the good one from being offered (OPS-03)', () => {
  const p = plan([viewOnly('bad', '2026-12-01', 15), entry('good', '2026-12-01', 60)], [day('2026-12-01')],
    { first_push: true, blocking_errors: [viewOnlyBlocker('2026-12-01')], blocking_error_codes: ['cannot_log_time'] });
  const edits = editsOf(p);
  assert.equal(P.firstPushCandidate(p, edits), 'good');
  // what the "keep only the smallest ready entry" button does
  for (const [id, ed] of edits) ed.include = id === 'good';
  assert.deepEqual(P.evaluatePlan(p, edits).blockers, []);
});

test('evaluatePlan tolerates the object form of errors and a missing day record', () => {
  const p = plan([entry('e1', '2026-12-01', 60, { errors: [{ code: 'cannot_log_time', message: 'No permission' }], error_codes: undefined })], []);
  const ev = P.evaluatePlan(p, editsOf(p));
  assert.ok(ev.blockers.some((b) => b.includes('No permission')));
  assert.equal(P.evaluatePlan({}, new Map()).includedCount, 0);
});

test('buildExecuteBody lists EVERY entry, carries the edits and only confirms flagged included days', () => {
  const p = plan([entry('e1', '2026-12-01', 120), entry('e2', '2026-12-01', 60, { include: false }), entry('e3', '2026-12-02', 30)], [day('2026-12-01', { flagged: true }), day('2026-12-02'), day('2026-12-03')]);
  const edits = editsOf(p);
  edits.get('e1').minutes = 100;
  edits.get('e1').comment = 'Edited';
  edits.get('e1').overrides.add('weekend');
  edits.get('e1').overrides.add('cap');
  edits.get('e3').ackLanguage = true;
  const body = P.buildExecuteBody(p, edits, new Set(['2026-12-01', '2026-12-02', '2026-12-03', '1999-01-01']));
  assert.deepEqual(Object.keys(body).sort(), ['confirm', 'confirm_days', 'entries', 'plan_id']);
  assert.equal(body.plan_id, 'p_1');
  assert.equal(body.confirm, true);
  assert.deepEqual(body.entries.map((x) => x.id), ['e1', 'e2', 'e3']);
  assert.deepEqual(body.entries[0], { id: 'e1', include: true, minutes: 100, comment: 'Edited', activity_id: 1, overrides: ['cap', 'weekend'], ack_language: false });
  assert.equal(body.entries[1].include, false);
  assert.equal(body.entries[2].ack_language, true);
  for (const e of body.entries) assert.deepEqual(Object.keys(e).sort(), ['ack_language', 'activity_id', 'comment', 'id', 'include', 'minutes', 'overrides'], 'only the keys the daemon accepts');
  assert.deepEqual(body.confirm_days, ['2026-12-01'], 'unflagged days and days outside the plan are never confirmed');
  const none = P.buildExecuteBody(p, edits, new Set());
  assert.deepEqual(none.confirm_days, []);
});

test('normalizeVerify accepts ids and ledger rows', () => {
  assert.deepEqual([...P.normalizeVerify({ missing_in_op: [3, 5] })].sort(), [3, 5]);
  assert.deepEqual([...P.normalizeVerify({ missing_in_op: [{ id: 4 }, { push_id: '9' }] })].sort(), [4, 9]);
  assert.deepEqual([...P.normalizeVerify({ pushes: [{ id: 1, missing_in_op: false }, { id: 2, missing_in_op: true }, { id: 3, status: 'missing_in_op' }] })].sort(), [2, 3]);
  assert.equal(P.normalizeVerify(null).size, 0);
  assert.equal(P.normalizeVerify({}).size, 0);
  assert.equal(P.normalizeVerify({ missing_in_op: 'nope' }).size, 0);
});

test('defaultRange starts at the oldest pushable day and ends yesterday', () => {
  const today = '2026-12-03';
  const days = [{ date: '2026-11-25', pushable_s: 100 }, { date: '2026-11-20', pushable_s: 0 }, { date: '2026-11-24', pushable_s: 50, dismissed: true }, { date: '2026-12-03', pushable_s: 10 },
    { date: '2026-10-01', pushable_s: 99 }, { date: '2026-12-01', pushable_s: 20 }];
  assert.deepEqual(P.defaultRange(days, today), { from: '2026-11-25', to: '2026-12-02', found: 2 }, 'today, dismissed, empty and older than 31 days are skipped');
  assert.deepEqual(P.defaultRange([], today), { from: '2026-12-02', to: '2026-12-02', found: 0 });
  assert.deepEqual(P.defaultRange(null, today), { from: '2026-12-02', to: '2026-12-02', found: 0 });
});

test('validateRange', () => {
  const today = '2026-12-03';
  assert.equal(P.validateRange('2026-11-25', '2026-12-02', today), null);
  assert.equal(P.validateRange('2026-12-02', '2026-12-02', today), null);
  assert.match(P.validateRange('', '2026-12-02', today), /both dates/);
  assert.match(P.validateRange('2026-02-31', '2026-12-02', today), /both dates/);
  assert.match(P.validateRange('2026-12-02', '2026-12-01', today), /not be after/);
  assert.match(P.validateRange('2026-12-01', '2026-12-04', today), /future/);
  assert.match(P.validateRange('2026-10-01', '2026-12-02', today), /at most 31 days/);
  assert.equal(P.validateRange('2026-11-02', '2026-12-02', today), null, '31 days inclusive is allowed');
  assert.match(P.validateRange('2026-11-01', '2026-12-02', today), /at most 31 days/);
});

// --- found by driving the real UI against the real daemon ------------------------------------------------------

test('previewRange: ticking Include today extends the end of the range to today', () => {
  assert.deepEqual(P.previewRange({ from: '2026-11-25', to: '2026-12-02' }, false, '2026-12-03'), { from: '2026-11-25', to: '2026-12-02' });
  assert.deepEqual(P.previewRange({ from: '2026-11-25', to: '2026-12-02' }, true, '2026-12-03'), { from: '2026-11-25', to: '2026-12-03' });
  assert.equal(P.validateRange('2026-11-25', P.previewRange({ from: '2026-11-25', to: '2026-12-02' }, true, '2026-12-03').to, '2026-12-03'), null, 'the extended range is valid');
});

test('toAfterTodayToggle keeps the tick and the To date consistent', () => {
  assert.equal(P.toAfterTodayToggle('2026-12-02', true, '2026-12-03'), '2026-12-03');
  assert.equal(P.toAfterTodayToggle('2026-12-03', false, '2026-12-03'), '2026-12-02', 'unticking undoes exactly the extension');
  assert.equal(P.toAfterTodayToggle('2026-11-30', false, '2026-12-03'), '2026-11-30', 'a range the user chose is left alone');
});

test('splitResults drops the skipped rows and counts them', () => {
  const r = [{ id: 'e1', status: 'created' }, { id: 'e2', status: 'skipped' }, { id: 'e3', status: 'unknown' }, { id: 'e4', status: 'skipped' }];
  const { shown, skipped } = P.splitResults(r);
  assert.deepEqual(shown.map((x) => x.id), ['e1', 'e3']);
  assert.equal(skipped, 2);
  assert.deepEqual(P.splitResults(undefined), { shown: [], skipped: 0 });
});

test('reapplyEdits counts only entries the user changed and lets untouched values follow the new proposal', () => {
  const p1 = plan([entry('e1', '2026-12-01', 120), entry('e2', '2026-12-02', 60)], [day('2026-12-01'), day('2026-12-02')]);
  const edits = editsOf(p1);
  edits.get('e1').minutes = 45; // changed by hand
  const saved = P.snapshotEdits(p1, edits);
  const p2 = plan([entry('n1', '2026-12-01', 120), entry('n2', '2026-12-02', 75)], [day('2026-12-01'), day('2026-12-02')]);
  const { edits: next, reapplied } = P.reapplyEdits(p2.entries, saved);
  assert.equal(reapplied, 1, 'two entries match, one was edited');
  assert.equal(next.get('n1').minutes, 45);
  assert.equal(next.get('n2').minutes, 75, 'an untouched entry takes the new proposal instead of the old minutes');
  assert.equal(P.isEdited(P.initialEdit(p1.entries[0]), { include: true, minutes: 120, activityId: 1 }), false);
});

test('evaluatePlan: the first-push rule leads the list of problems', () => {
  const entries = [entry('e1', '2026-12-01', 60), entry('e2', '2026-12-01', 30, { errors: ['Some other problem'], error_codes: ['wp_not_found'] })];
  const p = plan(entries, [day('2026-12-01')], { first_push: true });
  const ev = P.evaluatePlan(p, editsOf(p));
  assert.equal(ev.blockers[0], P.FIRST_PUSH_TEXT);
  assert.ok(ev.blockers.length > 1);
});

test('firstPushCandidate: the smallest included entry that has no problem when sent alone', () => {
  const entries = [entry('big', '2026-12-01', 120), entry('small-bad', '2026-12-01', 15, { errors: ['Work package not found'], error_codes: ['wp_not_found'] }), entry('mid', '2026-12-02', 30), entry('mid-earlier', '2026-12-01', 30)];
  const p = plan(entries, [day('2026-12-01'), day('2026-12-02')], { first_push: true });
  const edits = editsOf(p);
  assert.equal(P.firstPushCandidate(p, edits), 'mid-earlier', 'the 15 minute entry has a problem; of the two 30 minute entries the earlier day wins');
  edits.get('mid-earlier').include = false;
  edits.get('mid').include = false;
  assert.equal(P.firstPushCandidate(p, edits), 'big');
  edits.get('big').include = false;
  assert.equal(P.firstPushCandidate(p, edits), null, 'nothing included that is ready');
  // a flagged day cannot supply the entry unless the user confirmed it: the candidate is judged with the day confirmed, never silently
  const flagged = plan([entry('f', '2026-12-01', 15)], [day('2026-12-01', { flagged: true })], { first_push: true });
  assert.equal(P.firstPushCandidate(flagged, editsOf(flagged)), 'f');
});

// --- history, recovery of an unknown push, carried-over items (G3, G5, G9) -------------------------------------------

test('G9: only a remainder of at least one minute counts as unassigned time worth assigning', () => {
  assert.equal(P.MIN_ACTIONABLE_UNASSIGNED_S, 60);
  for (const s of [0, 1, 4, 59, 59.9, -5, NaN, null, undefined, 'x']) assert.equal(P.actionableUnassigned(s), 0, `${s} is not actionable`);
  for (const s of [60, 61, 4800]) assert.equal(P.actionableUnassigned(s), s);
  assert.equal(P.actionableUnassigned('120'), 120, 'a numeric string from JSON is read as a number');
});

test('G3: the verify range runs from the oldest created push to today and never exceeds the 400 days the daemon audits', () => {
  const today = '2026-12-04';
  const rows = (...days) => days.map((d) => ({ status: 'created', spent_on: d }));
  assert.equal(P.VERIFY_MAX_DAYS, 400);
  assert.equal(P.verifyRange([], today), null);
  assert.equal(P.verifyRange([{ spent_on: null }, { spent_on: 'garbage' }], today), null, 'rows without a usable day are ignored');
  assert.deepEqual(P.verifyRange(rows('2026-12-02', '2026-11-20'), today), { from: '2026-11-20', to: today, older: 0 });
  // older than the preview's 31 days: the range simply follows the ledger
  assert.deepEqual(P.verifyRange(rows('2026-10-20'), today), { from: '2026-10-20', to: today, older: 0 });
  const edge = P.verifyRange(rows(P_addDays(today, -399)), today);
  assert.deepEqual(edge, { from: P_addDays(today, -399), to: today, older: 0 }, 'exactly 400 days inclusive is allowed');
  const clamped = P.verifyRange(rows(P_addDays(today, -400), P_addDays(today, -900), '2026-12-01'), today);
  assert.deepEqual(clamped, { from: P_addDays(today, -399), to: today, older: 2 });
  const days = (Date.parse(`${clamped.to}T00:00:00Z`) - Date.parse(`${clamped.from}T00:00:00Z`)) / 86400000 + 1;
  assert.equal(days, 400);
  assert.deepEqual(P.verifyRange(rows('2026-12-09'), today), { from: today, to: today, older: 0 }, 'a day after today is pulled back so the range is never reversed');
});

test('G5: a ledger row offers only what the daemon would accept', () => {
  const none = { release: false, markCreated: false, markNotCreated: false, recheck: false, refresh: false };
  assert.deepEqual(P.rowActions({ status: 'created', in_flight: false }), { ...none, release: true });
  for (const status of ['unknown', 'pending']) {
    assert.deepEqual(P.rowActions({ status, in_flight: false }), { ...none, markCreated: true, markNotCreated: true, recheck: true });
    assert.deepEqual(P.rowActions({ status }), { ...none, markCreated: true, markNotCreated: true, recheck: true }, 'a missing flag is not in flight');
    assert.deepEqual(P.rowActions({ status, in_flight: true }), { ...none, refresh: true }, 'in flight: nothing but a refresh');
  }
  assert.deepEqual(P.rowActions({ status: 'created', in_flight: true }), { ...none, refresh: true }, 'fail closed even for a combination the daemon never sends');
  assert.deepEqual(P.rowActions({ status: 'unknown', in_flight: 'false' }), { ...none, refresh: true }, 'anything but a clear false hides the buttons');
  for (const status of ['failed', 'released', 'weird']) assert.deepEqual(P.rowActions({ status }), none);
  assert.deepEqual(P.rowActions(null), none);
});

test('G5: the resolve body carries each acknowledgement only on its own action and only as true', () => {
  assert.deepEqual(P.resolveBody('release'), { action: 'release', confirm: true });
  assert.deepEqual(P.resolveBody('release', { acknowledgeDuplicateRisk: true }), { action: 'release', confirm: true, acknowledge_duplicate_risk: true });
  assert.deepEqual(P.resolveBody('release', { acknowledgeMismatch: true }), { action: 'release', confirm: true }, 'the mismatch flag does not belong to a release');
  assert.deepEqual(P.resolveBody('confirm', { entryId: 9876 }), { action: 'confirm', confirm: true, op_time_entry_id: 9876 });
  assert.deepEqual(P.resolveBody('confirm', { entryId: 9876, acknowledgeMismatch: true }), { action: 'confirm', confirm: true, op_time_entry_id: 9876, acknowledge_mismatch: true });
  assert.deepEqual(P.resolveBody('confirm', { entryId: 9876, acknowledgeDuplicateRisk: true }), { action: 'confirm', confirm: true, op_time_entry_id: 9876 }, 'nor the other way round');
  for (const truthy of ['true', 1, 'yes', {}, [1]]) {
    assert.ok(!('acknowledge_duplicate_risk' in P.resolveBody('release', { acknowledgeDuplicateRisk: truthy })), `${JSON.stringify(truthy)} is not true`);
    assert.ok(!('acknowledge_mismatch' in P.resolveBody('confirm', { entryId: 1, acknowledgeMismatch: truthy })));
  }
});

test('G5: candidate ids and mismatch fields from a 409 are cleaned before they are shown or sent', () => {
  assert.deepEqual(P.candidateIds({ candidate_ids: [9877, 9876] }), [9876, 9877], 'ascending');
  assert.deepEqual(P.candidateIds({ candidate_ids: ['<b>', -1, 0, 1.5, null, true, '77', 5, 5, 2 ** 31, 2 ** 31 - 1] }), [5, 2 ** 31 - 1], 'plain positive integers inside the daemon id range, once each');
  assert.deepEqual(P.candidateIds({ candidate_ids: Array.from({ length: 80 }, (_, i) => i + 1) }).length, 20, 'a hostile list is cut');
  for (const bad of [null, undefined, {}, { candidate_ids: 'x' }, { candidate_ids: { 0: 1 } }, 5, 'x']) assert.deepEqual(P.candidateIds(bad), []);
  assert.deepEqual(P.mismatchFields({ mismatch: ['minutes', 'day', 'day', 'owner', 'work package'] }), ['day', 'work package', 'minutes', 'owner'], 'known words only, once, in a fixed order');
  assert.deepEqual(P.mismatchFields({ mismatch: ['<img src=x>', 7, null, 'owner'] }), ['owner']);
  for (const bad of [null, undefined, {}, { mismatch: 'day' }, 3]) assert.deepEqual(P.mismatchFields(bad), []);
  assert.equal(P.mismatchText(['day']), 'the day');
  assert.equal(P.mismatchText(['day', 'minutes']), 'the day and the minutes');
  assert.equal(P.mismatchText(['day', 'work package', 'owner']), 'the day, the work package and the owner');
  assert.equal(P.mismatchText([]), 'something');
});

test('G5: what a re-check found, in words, and whether it settled the row', () => {
  const created = P.recheckNote({ outcome: 'created', candidates: 1, push: { op_time_entry_id: 9876 } });
  assert.equal(created.settled, true);
  assert.match(created.text, /#9876/);
  const none = P.recheckNote({ outcome: 'not_found', candidates: 0 });
  assert.equal(none.settled, false);
  assert.match(none.text, /no entry that matches/i);
  assert.match(none.text, /Mark as not created/);
  const many = P.recheckNote({ outcome: 'ambiguous', candidates: 3 });
  assert.equal(many.settled, false);
  assert.match(many.text, /3 entries match/);
  assert.match(P.recheckNote({ outcome: 'ambiguous', candidates: null }).text, /several entries match/);
  const other = P.recheckNote({ outcome: 'released' });
  assert.equal(other.settled, true, 'someone else settled it: the list must be reloaded');
  assert.match(other.text, /released/);
  assert.equal(P.recheckNote(null).settled, false);
  assert.match(P.recheckNote({ outcome: '<b>x</b>' }).text, /^This push was already settled/, 'an unknown word is not echoed as markup');
});

test('G5: carried-over items from the preview are validated, summed and ordered', () => {
  const p = { unplanned: { small_items: [{ date: '2026-12-02', wp_id: 5, seconds: 420 }, { date: '2026-12-01', wp_id: 9, seconds: 180 }, { date: '2026-12-01', wp_id: 3, seconds: 59.6 },
    { date: 'x', wp_id: 1, seconds: 5 }, null, { date: '2026-12-01', wp_id: 'a', seconds: 5 }, { date: '2026-12-01', wp_id: 3, seconds: 0 }, { date: '2026-12-01', wp_id: 3, seconds: -1 }, 'x'] } };
  const c = P.carriedItems(p);
  assert.deepEqual(c.items.map((i) => [i.date, i.wp_id, i.seconds]), [['2026-12-01', 3, 59.6], ['2026-12-01', 9, 180], ['2026-12-02', 5, 420]]);
  assert.equal(c.seconds, 59.6 + 180 + 420);
  assert.equal(c.more, 0);
  for (const bad of [null, {}, { unplanned: null }, { unplanned: {} }, { unplanned: { small_items: 'x' } }]) assert.deepEqual(P.carriedItems(bad), { items: [], seconds: 0, more: 0 });
  const long = P.carriedItems({ unplanned: { small_items: Array.from({ length: 500 }, (_, i) => ({ date: '2026-12-01', wp_id: i + 1, seconds: 60 })) } });
  assert.equal(long.items.length, 100, 'a hostile list is cut');
  assert.equal(long.more, 400, 'and says how much was cut');
  assert.equal(long.seconds, 500 * 60, 'the total still counts every valid item');
});
