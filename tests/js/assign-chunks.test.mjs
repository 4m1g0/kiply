// D5: the daemon answers 400 bad_clauses ("at most 20 clauses per request") to POST /api/assign with more than 20 clauses, and the Assign
// view (Accept N suggestions) and the assign dialog sent every clause of a work package in ONE call. Both now cut the clauses into calls of
// at most 20 (the daemon appends the later calls to the rule the first one made) and undo them all in ONE call: a later call appended to
// the rule of an earlier one and an undo writes the rule again, so the restore records have to be merged (oldest content, newest stamp).
// Run: node --test tests/js/assign-chunks.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody, fakeEvent } from './view-fakedom.mjs';

installFakeDom();
const A = await import('../../kiply/web/views/assign.js');
const D = await import('../../kiply/web/assign_dialog.js');
const UI = await import('../../kiply/web/ui.js');

const LIMIT = 20; // rules.MAX_CLAUSES
// calls 2 and 3 appended to rule 7, which call 1 made: the oldest content is the state before call 2, the newest stamp is the one call 3 left
const MERGED_UNDO = { created_rule_ids: [7], created_manual_ids: [], replaced: [{ rule_id: 7, clauses: [{ before_call: 2 }], expected_updated_at: 3 }] };
const settle = (ms = 30) => new Promise((r) => setTimeout(r, ms));
const clause = (i) => ({ app: 'vscode', project: `p${String(i).padStart(3, '0')}` });
const range = { from: '2026-11-30', to: '2026-12-02' };

/** POST /api/assign as the daemon answers it: more than 20 clauses is a 400, every call that is accepted gets its own ids. */
function daemon({ failCall = 0 } = {}) {
  const sent = [];
  const undone = [];
  const refused = [];
  const routes = {
    'POST /api/assign': (_q, body) => {
      if ((body.clauses || []).length > LIMIT) {
        refused.push(body);
        return { __status: 400, json: { error: { code: 'bad_clauses', message: `at most ${LIMIT} clauses per request` } } };
      }
      sent.push(body);
      if (failCall && sent.length === failCall) return { __status: 500, json: { error: { code: 'internal', message: 'disk is full' } } };
      const n = sent.length;
      // the first call creates the rule; a later call appends to it and reports the restore record of that rule
      return { created_rule_ids: n === 1 ? [7] : [], created_manual_ids: body.persist ? [] : [100 + n], replaced_rule_ids: n === 1 ? [] : [7], replaced: n === 1 ? [] : [{ rule_id: 7, clauses: [{ before_call: n }], expected_updated_at: n }], affected_s: 60, warnings: [] };
    },
    'POST /api/assign/undo': (_q, body) => { undone.push(body); return { ok: true }; },
    'POST /api/rules/preview': () => ({ seconds: 0, days: {}, unpushed_days: 0 }),
  };
  return { routes, sent, undone, refused };
}

// ------------------------------------------------------------------------------------------ the Assign view

const cand = (id) => ({ wp_id: id, wp_key: `K-${id}`, subject: `Subject ${id}`, score: 0.9, reasons: ['branch matches'] });
const suggestions = (n, wp = 1234) => ({ suggestions: Array.from({ length: n }, (_, i) => ({ ctx_key: `c${i}`, label: `Context ${i}`, clause: clause(i), seconds: 600, strong: true, candidates: [cand(wp)] })) });

async function mountView(n, extra = {}) {
  resetBody();
  UI.state.range = { ...range };
  const d = daemon(extra);
  installFetch({ 'GET /api/activities': () => ({ from: range.from, to: range.to, groups: [] }), 'GET /api/suggestions': () => suggestions(n), ...d.routes });
  const cap = { toasts: [], confirms: [] };
  Object.assign(A.deps, {
    openAssignDialog: async () => ({ changed: false }),
    openBlockDialog: async () => ({ changed: false }),
    confirmDialog: async (a) => { cap.confirms.push(a); return true; },
    toast: (m, o) => { cap.toasts.push([m, o]); return { dismiss() {} }; },
    navigate: () => {},
    announceChange: () => {},
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await A.default.render(container, {});
  return { ...d, cap, container, view: A.default };
}

const acceptAll = (container) => findAll(container, (n) => n.tagName === 'BUTTON' && /^Accept \d+ suggestions? ≥/.test(n.textContent))[0];

test('Accept all: 45 strong suggestions for one work package are sent in calls of at most 20 clauses, in order, none lost', async () => {
  const { container, view, sent, refused, cap } = await mountView(45);
  try {
    acceptAll(container).click();
    await settle(80);
    assert.deepEqual(refused, [], 'the daemon refused a call with more than 20 clauses');
    assert.deepEqual(sent.map((b) => b.clauses.length), [20, 20, 5]);
    assert.deepEqual(sent.flatMap((b) => b.clauses), Array.from({ length: 45 }, (_, i) => clause(i)), 'every clause, once, in the order of the list');
    for (const b of sent) assert.deepEqual({ ...b, clauses: null }, { clauses: null, action: 'assign', wp: { id: 1234 }, persist: true, applies_from: '2026-11-30', activity_id: null, comment: null, scope: range });
    assert.ok(!cap.toasts.some(([m]) => /Could not apply|Stopped after/.test(m)), cap.toasts.map(([m]) => m).join(' | '));
    assert.ok(cap.toasts.some(([m, o]) => o && o.actionLabel === 'Undo' && /assigned by 1 rule\(s\)/.test(m)), 'a success toast with Undo');
  } finally {
    view.destroy();
  }
});

test('Accept all: Undo is one call that restores the rule to what it was before the FIRST call (oldest content, newest stamp)', async () => {
  const { container, view, undone, cap } = await mountView(45);
  try {
    acceptAll(container).click();
    await settle(80);
    const toast = cap.toasts.find(([, o]) => o && o.actionLabel === 'Undo');
    await toast[1].onAction();
    assert.deepEqual(undone, [MERGED_UNDO], 'one undo for the three calls: records of rule 7 merged, the rule the first call made deleted');
    assert.match(cap.toasts.at(-1)[0], /Undone/);
  } finally {
    view.destroy();
  }
});

test('Accept all: exactly 20 suggestions stay one call, as before', async () => {
  const { container, view, sent } = await mountView(20);
  try {
    acceptAll(container).click();
    await settle(60);
    assert.deepEqual(sent.map((b) => b.clauses.length), [20]);
  } finally {
    view.destroy();
  }
});

test('Accept all: when a later call fails the toast says how far it got and Undo only reverses what was applied', async () => {
  const { container, view, sent, undone, cap } = await mountView(45, { failCall: 2 });
  try {
    acceptAll(container).click();
    await settle(80);
    assert.equal(sent.length, 2, 'it stops at the failed call');
    const err = cap.toasts.find(([m]) => /Stopped after 1 of 3: disk is full/.test(m));
    assert.ok(err, cap.toasts.map(([m]) => m).join(' | '));
    assert.equal(err[1].actionLabel, 'Undo those');
    await err[1].onAction();
    assert.deepEqual(undone, [{ created_rule_ids: [7], created_manual_ids: [], replaced: [] }], 'only the first call was applied');
  } finally {
    view.destroy();
  }
});

test('acceptBodies: a group over the limit is cut into calls of 20, a small one is not', () => {
  const group = { wp_id: 5, clauses: Array.from({ length: 41 }, (_, i) => clause(i)) };
  const bodies = A.acceptBodies(group, range);
  assert.deepEqual(bodies.map((b) => b.clauses.length), [20, 20, 1]);
  assert.deepEqual(A.acceptBodies({ wp_id: 5, clauses: [clause(1)] }, range).length, 1);
});

// ------------------------------------------------------------------------------------------ the assign dialog

const wp = { id: 4217, key: 'APEX-17', subject: 'CSV export', project: 'atlas', can_log_time: true, in_scope: true };
const items = (n) => Array.from({ length: n }, (_, i) => ({ clause: clause(i), label: `Context ${i}`, seconds: 600, checked: true }));
const toastBoxes = () => findAll(document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'));

async function submitDialog(n, { persist = true, ranges = null, failCall = 0 } = {}) {
  resetBody();
  const d = daemon({ failCall });
  installFetch(d.routes);
  const done = D.openAssignDialog({ clauses: items(n), ranges, seconds: 600 * n, defaults: { wp, persist }, scope: range });
  findAll(document.body, (x) => x.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
  await settle(80);
  return { ...d, done };
}

async function finish({ done }) {
  document.body.querySelector?.('dialog')?.close?.();
  await Promise.race([done, settle(50)]);
  for (const t of toastBoxes()) findAll(t, (x) => x.tagName === 'BUTTON' && x.getAttribute('aria-label') === 'Dismiss notification')[0]?.click();
}

test('dialog: 45 ticked contexts remembered as a rule are sent in calls of at most 20 clauses', async () => {
  const run = await submitDialog(45);
  assert.deepEqual(run.refused, [], 'the daemon refused a call with more than 20 clauses');
  assert.deepEqual(run.sent.map((b) => b.clauses.length), [20, 20, 5]);
  assert.deepEqual(run.sent.flatMap((b) => b.clauses), Array.from({ length: 45 }, (_, i) => clause(i)));
  for (const b of run.sent) assert.deepEqual([b.persist, b.action, b.wp, b.applies_from === run.sent[0].applies_from], [true, 'assign', { id: 4217 }, true], 'the same rule attributes in every call');
  assert.ok(!toastBoxes().some((t) => /Could not/.test(t.textContent)));
  assert.equal(findAll(document.body, (x) => (x.attrs.get('class') || '').includes('notice-error')).length, 0, 'no error in the dialog');
  await finish(run);
});

test('dialog: ticked time ranges are assigned once, by the first call only', async () => {
  const ranges = [{ start: 1764745000, end: 1764748600, track: 'foreground' }];
  const run = await submitDialog(21, { ranges });
  assert.deepEqual(run.sent.map((b) => b.clauses.length), [20, 1]);
  assert.deepEqual(run.sent[0].ranges, [{ start: 1764745000, end: 1764748600, track: 'foreground' }]);
  assert.equal('ranges' in run.sent[1], false, 'the ranges would be assigned twice');
  await finish(run);
});

test('dialog: a one-off assignment (no rule) of 21 contexts keeps its scope in every call', async () => {
  const run = await submitDialog(21, { persist: false });
  assert.deepEqual(run.refused, []);
  assert.deepEqual(run.sent.map((b) => b.clauses.length), [20, 1]);
  for (const b of run.sent) assert.deepEqual([b.persist, b.scope], [false, range]);
  await finish(run);
});

test('dialog: 20 contexts are still one call with every field of the body', async () => {
  const run = await submitDialog(20);
  assert.equal(run.sent.length, 1);
  assert.deepEqual(Object.keys(run.sent[0]).sort(), ['action', 'activity_id', 'applies_from', 'clauses', 'comment', 'name', 'persist', 'wp']);
  await finish(run);
});

test('dialog: the Undo of a chunked assign is one call that takes every part back', async () => {
  const run = await submitDialog(45);
  const undo = toastBoxes().flatMap((t) => findAll(t, (x) => x.tagName === 'BUTTON' && x.textContent === 'Undo'))[0];
  assert.ok(undo, 'an Undo button in the toast');
  undo.click();
  await settle(60);
  assert.deepEqual(run.undone, [MERGED_UNDO]);
  await finish(run);
});

test('dialog: when a later call fails it says how far it got, offers to undo that part and reports the change', async () => {
  const run = await submitDialog(45, { failCall: 2 });
  assert.equal(run.sent.length, 2, 'it stops at the failed call');
  const text = toastBoxes().map((t) => t.textContent).join(' | ');
  assert.match(text, /Stopped after 1 of 3: disk is full/);
  const undo = toastBoxes().flatMap((t) => findAll(t, (x) => x.tagName === 'BUTTON' && x.textContent === 'Undo those'))[0];
  assert.ok(undo, 'Undo those');
  undo.click();
  await settle(60);
  assert.deepEqual(run.undone, [{ created_rule_ids: [7], created_manual_ids: [], replaced: [] }]);
  assert.deepEqual(await Promise.race([run.done, settle(80).then(() => 'open')]), { changed: true }, 'the dialog closed and told the caller that something changed');
  await finish(run);
});

test('dialog: a failure of the very first call stays inline in the dialog, as before', async () => {
  const run = await submitDialog(45, { failCall: 1 });
  assert.equal(run.sent.length, 1);
  const err = findAll(document.body, (x) => (x.attrs.get('class') || '').includes('notice-error'))[0];
  assert.ok(err && /disk is full/.test(err.textContent), 'the error is shown in the dialog');
  assert.deepEqual(run.undone, []);
  await finish(run);
});

test('undoBody: one response keeps its ids and records; the records of a rule that several calls touched become one', () => {
  const rec = (rule_id, call, stamp) => ({ rule_id, clauses: [{ call }], enabled: true, applies_until: null, expected_updated_at: stamp });
  assert.deepEqual(UI.undoBody({ created_rule_ids: [3], created_manual_ids: [9], replaced: [rec(5, 1, 10)] }), { created_rule_ids: [3], created_manual_ids: [9], replaced: [rec(5, 1, 10)] });
  assert.deepEqual(UI.undoBody({}), { created_rule_ids: [], created_manual_ids: [], replaced: [] });
  assert.deepEqual(UI.undoBody({ replaced_rule_ids: [4] }).replaced, [4], 'an older daemon that only reports ids: passed on as before');
  const merged = UI.undoBody([
    { created_rule_ids: [3], replaced: [rec(5, 1, 10)] },
    { created_rule_ids: [], replaced: [rec(5, 2, 11), rec(6, 2, 11)] },
    { created_rule_ids: [], created_manual_ids: [8], replaced: [rec(5, 3, 12)] },
  ]);
  assert.deepEqual(merged.created_rule_ids, [3]);
  assert.deepEqual(merged.created_manual_ids, [8]);
  assert.deepEqual(merged.replaced, [rec(5, 1, 12), rec(6, 2, 11)], 'rule 5: the content before the first call, the stamp the last call left');
});
