// "Proposals from Claude" (kiply/web/proposals.js): the panel on the Assign view and the banner on the Push view.
// Claude only proposes: Accept asks the daemon to apply the stored proposal (the same POST /api/assign), Edit opens the shared assign
// dialog filled in, Reject drops it, and a push proposal only offers a range to preview. Run: node --test tests/js/view-proposals.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const P = await import('../../kiply/web/proposals.js');

const WP = { id: 1234, key: 'APEX-17', subject: 'Add CSV export to reports', project_id: 320, project_name: 'Apex Platform' };
const assign = (id, extra = {}) => ({ id, kind: 'assign', status: 'pending', day: '2026-12-01', scope: 'day', action: 'assign', clause: { app: 'chrome', domain: 'github.com' }, label: `Chrome · site-${id}`, wp_id: 1234, wp: WP, seconds: 3600, confidence: 0.9, rationale: 'Went to APEX-17 on 5 of 6 days.', window: null, applies_from: null, activity_id: null, comment: null, warnings: [], ...extra });
const push = (id, extra = {}) => ({ id, kind: 'push', status: 'pending', day: '2026-11-30', from: '2026-11-30', to: '2026-12-01', note: 'Both days are assigned.', summary: { entries: 6, minutes: 690, blocking_errors: [], unassigned_s: 0 }, ...extra });

const button = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === label)[0];
const buttons = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === label);
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

/** Replace the panel's collaborators: every call is recorded, and `answers` maps "METHOD path" to a response or an error. */
function fake(answers = {}) {
  const calls = [];
  const toasts = [];
  P.deps.get = async (path, q) => { calls.push(['GET', path, q]); const a = answers[`GET ${path}`]; if (a instanceof Error) throw a; return typeof a === 'function' ? a(q) : a || { proposals: [], pending: 0 }; };
  P.deps.post = async (path, body) => { calls.push(['POST', path, body]); const a = answers[`POST ${path}`]; if (a instanceof Error) throw a; return typeof a === 'function' ? a(body) : a || {}; };
  P.deps.toast = (text, opts) => { toasts.push({ text, ...opts }); };
  P.deps.announceChange = () => { calls.push(['announce']); };
  P.deps.confirmDialog = async () => true;
  P.deps.openAssignDialog = async (o) => { calls.push(['dialog', o]); return answers.dialog || { changed: false }; };
  return { calls, toasts };
}

test('assignProposals keeps pending assignments, newest day first and the longest first within a day', () => {
  const out = P.assignProposals({ proposals: [assign(1, { day: '2026-11-30' }), assign(2, { seconds: 600 }), assign(3, { seconds: 1200 }), assign(4, { status: 'accepted' }), push(5), null] });
  assert.deepEqual(out.map((p) => p.id), [3, 2, 1]);
  assert.deepEqual(P.groupByDay(out).map((g) => [g.day, g.items.length, g.seconds]), [['2026-12-01', 2, 1800], ['2026-11-30', 1, 3600]]);
  assert.deepEqual(P.assignProposals(null), []);
  assert.deepEqual(P.pushProposals({ proposals: [push(1), push(2), assign(3)] }).map((p) => p.id), [2, 1]);
});

test('scope, confidence and target are said in words the user can decide on', () => {
  assert.equal(P.scopeText(assign(1, { scope: 'rule' })), 'Permanent rule');
  assert.equal(P.scopeText(assign(1)), 'This day only');
  assert.match(P.scopeText(assign(1, { scope: 'window', window: { start: 1796636100, end: 1796636700 } })), /^Only \d\d:\d\d–\d\d:\d\d$/);
  assert.equal(P.scopeKind(assign(1, { scope: 'rule' })), 'warn', 'a permanent rule is the weighty choice');
  assert.deepEqual([0.95, 0.8, 0.6, 0.5, 0.2, 'x'].map((c) => P.confidenceText(c).text), ['High confidence', 'High confidence', 'Medium confidence', 'Medium confidence', 'Low confidence', 'Low confidence']);
  assert.equal(P.targetText(assign(1)), '→ APEX-17 Add CSV export to reports');
  assert.equal(P.targetText(assign(1, { wp: null })), '→ #1234');
  assert.equal(P.targetText(assign(1, { action: 'ignore', wp_id: null, wp: null })), 'Ignore as not work');
  assert.equal(P.pushSummaryText(push(1)), '6 entries, 11 h 30 min');
  assert.equal(P.pushSummaryText(push(1, { summary: { entries: 1, minutes: 120, unassigned_s: 1500 } })), '1 entry, 2 h; 25m still unassigned');
});

test('the dialog opens with the proposal filled in: scope day -> the day, window -> that window, rule -> persistent', () => {
  const day = P.dialogOptions(assign(1, { comment: 'Review', activity_id: 3 }));
  assert.deepEqual(day.scope, { from: '2026-12-01', to: '2026-12-01' });
  assert.equal(day.window, null);
  assert.deepEqual(day.defaults, { action: 'assign', persist: false, name: 'Chrome · site-1', wp: WP, activity_id: 3, comment: 'Review' });
  assert.deepEqual(day.clauses, [{ clause: { app: 'chrome', domain: 'github.com' }, label: 'Chrome · site-1', seconds: 3600, checked: true }]);
  const win = P.dialogOptions(assign(1, { scope: 'window', window: { start: 100, end: 200 } }));
  assert.deepEqual(win.window, { start: 100, end: 200 });
  assert.equal(win.defaults.persist, false);
  const rule = P.dialogOptions(assign(1, { scope: 'rule', applies_from: '2026-11-30' }));
  assert.equal(rule.defaults.persist, true);
  assert.equal(rule.defaults.applies_from, '2026-11-30');
  const ign = P.dialogOptions(assign(1, { action: 'ignore', wp_id: null, wp: null }));
  assert.equal(ign.defaults.action, 'ignore');
  assert.equal('wp' in ign.defaults, false);
});

test('the panel is hidden without proposals and lists them by day with scope, confidence, target and why', () => {
  fake();
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [] });
  assert.equal(panel.node.hidden, true);
  panel.setProposals({ proposals: [assign(1, { scope: 'rule' }), assign(2), assign(3, { day: '2026-11-30', confidence: 0.3, warnings: ['out_of_scope'] })] });
  assert.equal(panel.node.hidden, false);
  const t = panel.node.textContent;
  for (const part of ['Proposals from Claude', 'Chrome · site-1', 'Permanent rule', 'This day only', 'High confidence', 'Low confidence', '→ APEX-17', 'Went to APEX-17 on 5 of 6 days.', 'outside the allowed project scope', 'Claude only proposes']) assert.ok(t.includes(part), `${part} in ${t}`);
  assert.equal(buttons(panel.node, 'Accept all 2').length, 1, 'a day with several proposals offers Accept all; a day with one does not');
  assert.equal(buttons(panel.node, 'Accept').length, 3);
  assert.equal(panel.count, 3);
});

test('what Claude wrote is text: markup in a label or rationale is never parsed', () => {
  fake();
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(1, { label: '<img src=x onerror=alert(1)>', rationale: '<script>alert(1)</script>' })] });
  assert.equal(findAll(panel.node, (n) => n.tagName === 'IMG' || n.tagName === 'SCRIPT').length, 0);
  assert.ok(panel.node.textContent.includes('<img src=x onerror=alert(1)>'));
});

test('Accept asks the daemon to apply it, tells what was assigned and offers an Undo that undoes exactly that', async () => {
  const applied = { affected_s: 3600, created_rule_ids: [], created_manual_ids: [11], replaced: [], warnings: [], rule: null };
  const f = fake({ 'POST /api/proposals/1/accept': { proposal: assign(1, { status: 'accepted' }), assign: applied }, 'GET /api/proposals': { proposals: [] } });
  const changes = [];
  const panel = P.createProposalsPanel({ onChanged: () => changes.push(1) });
  panel.setProposals({ proposals: [assign(1)] });
  button(panel.node, 'Accept').click();
  await flush();
  await flush();
  assert.deepEqual(f.calls.filter((c) => c[0] === 'POST').map((c) => c[1]), ['/api/proposals/1/accept']);
  assert.equal(f.toasts[0].text, 'Assigned 1h 00m to APEX-17 Add CSV export to reports (this day only).');
  assert.equal(f.toasts[0].actionLabel, 'Undo');
  assert.equal(changes.length, 1);
  assert.equal(panel.node.hidden, true, 'it is gone from the list');
  await f.toasts[0].onAction();
  const undo = f.calls.find((c) => c[1] === '/api/assign/undo');
  assert.deepEqual(undo[2], { created_rule_ids: [], created_manual_ids: [11], replaced: [] });
});

test('a failed accept says so and the proposal stays', async () => {
  const f = fake({ 'POST /api/proposals/1/accept': Object.assign(new Error('That work package does not exist'), { code: 'wp_not_found' }), 'GET /api/proposals': { proposals: [assign(1)] } });
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(1)] });
  button(panel.node, 'Accept').click();
  await flush();
  await flush();
  assert.match(f.toasts[0].text, /Could not accept: That work package does not exist/);
  assert.equal(f.toasts[0].kind, 'error');
  assert.equal(panel.node.hidden, false);
});

test('Accept all of a day asks first, applies each in order and makes one Undo for all of them', async () => {
  const answers = {};
  for (const id of [1, 2]) answers[`POST /api/proposals/${id}/accept`] = { assign: { affected_s: 1800, created_rule_ids: [], created_manual_ids: [id * 10], replaced: [] } };
  answers['GET /api/proposals'] = { proposals: [] };
  const f = fake(answers);
  let asked = null;
  P.deps.confirmDialog = async (o) => { asked = o; return true; };
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(1, { scope: 'rule' }), assign(2)] });
  button(panel.node, 'Accept all 2').click();
  await flush();
  await flush();
  assert.equal(asked.title, 'Accept 2 proposals?');
  assert.ok(asked.body.textContent.includes('1 of them is a permanent rule'));
  assert.deepEqual(f.calls.filter((c) => c[0] === 'POST').map((c) => c[1]), ['/api/proposals/1/accept', '/api/proposals/2/accept']);
  assert.equal(f.toasts.length, 1);
  assert.match(f.toasts[0].text, /2 of 2 accepted, 1h 00m assigned\./);
  await f.toasts[0].onAction();
  assert.deepEqual(f.calls.find((c) => c[1] === '/api/assign/undo')[2].created_manual_ids, [10, 20]);
});

test('Accept all does nothing when the user declines, and stops at the first failure keeping what was done undoable', async () => {
  const f = fake({ 'POST /api/proposals/1/accept': { assign: { affected_s: 600, created_rule_ids: [], created_manual_ids: [5], replaced: [] } }, 'POST /api/proposals/2/accept': new Error('boom'), 'GET /api/proposals': { proposals: [assign(2)] } });
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(1), assign(2)] });
  P.deps.confirmDialog = async () => false;
  button(panel.node, 'Accept all 2').click();
  await flush();
  assert.equal(f.calls.filter((c) => c[0] === 'POST').length, 0);
  P.deps.confirmDialog = async () => true;
  button(panel.node, 'Accept all 2').click();
  await flush();
  await flush();
  assert.match(f.toasts[0].text, /1 of 2 accepted.*Stopped: boom/);
  assert.equal(f.toasts[0].kind, 'error');
  assert.equal(f.toasts[0].actionLabel, 'Undo');
});

test('Edit opens the assign dialog filled in and, once the user saved, closes the proposal as accepted', async () => {
  const f = fake({ dialog: { changed: true }, 'GET /api/proposals': { proposals: [] } });
  const changes = [];
  const panel = P.createProposalsPanel({ onChanged: () => changes.push(1) });
  panel.setProposals({ proposals: [assign(7, { scope: 'window', window: { start: 100, end: 200 } })] });
  button(panel.node, 'Edit…').click();
  await flush();
  await flush();
  const opened = f.calls.find((c) => c[0] === 'dialog')[1];
  assert.deepEqual(opened.window, { start: 100, end: 200 });
  assert.deepEqual(f.calls.find((c) => c[1] === '/api/proposals/7/resolve')[2], { status: 'accepted' });
  assert.equal(changes.length, 1);
});

test('closing the dialog without saving leaves the proposal alone', async () => {
  const f = fake({ dialog: { changed: false } });
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(7)] });
  button(panel.node, 'Edit…').click();
  await flush();
  await flush();
  assert.equal(f.calls.filter((c) => c[0] === 'POST').length, 0);
});

test('Reject drops the proposal and nothing is assigned', async () => {
  const f = fake({ 'GET /api/proposals': { proposals: [] } });
  const panel = P.createProposalsPanel();
  panel.setProposals({ proposals: [assign(3)] });
  button(panel.node, 'Reject').click();
  await flush();
  await flush();
  assert.deepEqual(f.calls.filter((c) => c[0] === 'POST').map((c) => c[1]), ['/api/proposals/3/reject']);
  assert.equal(panel.node.hidden, true);
});

test('loadProposals never throws: an older daemon or a hiccup means no proposals', async () => {
  fake({ 'GET /api/proposals': new Error('404') });
  assert.deepEqual(await P.loadProposals(), { proposals: [], pending: 0 });
});

test('the push banner shows the range, the note and the summary, and says that nothing is sent', () => {
  fake();
  const banner = P.createPushBanner({ onUse: () => {} });
  banner.setProposals({ proposals: [assign(1)] });
  assert.equal(banner.node.hidden, true, 'assignment proposals do not belong here');
  banner.setProposals({ proposals: [push(2, { summary: { entries: 3, minutes: 300, blocking_errors: ['Day over the cap'], unassigned_s: 0 } })] });
  assert.equal(banner.node.hidden, false);
  const t = banner.node.textContent;
  for (const part of ['Claude suggests pushing', 'Mon 30 Nov', 'Tue 1 Dec', 'Both days are assigned.', '3 entries, 5 h', 'Blocked: Day over the cap', 'Nothing is sent']) assert.ok(t.includes(part), `${part} in ${t}`);
});

test('Preview this range closes the proposal and hands the range to the view; Dismiss rejects it', async () => {
  const f = fake({ 'GET /api/proposals': { proposals: [] } });
  const used = [];
  const banner = P.createPushBanner({ onUse: (p) => used.push([p.from, p.to]) });
  banner.setProposals({ proposals: [push(2)] });
  button(banner.node, 'Preview this range').click();
  await flush();
  await flush();
  assert.deepEqual(f.calls.find((c) => c[1] === '/api/proposals/2/resolve')[2], { status: 'accepted' });
  assert.deepEqual(used, [['2026-11-30', '2026-12-01']]);
  assert.equal(f.calls.some((c) => String(c[1]).includes('/api/push')), false, 'no push, no preview: the view decides what to do with the range');
  banner.setProposals({ proposals: [push(3)] });
  button(banner.node, 'Dismiss').click();
  await flush();
  await flush();
  assert.ok(f.calls.some((c) => c[1] === '/api/proposals/3/reject'));
  assert.equal(banner.node.hidden, true);
});
