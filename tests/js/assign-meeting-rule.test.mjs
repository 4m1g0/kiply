// A permanent rule on a meeting must use the clause the daemon proposes (proposed_clause: the title with its dates and numbers as wildcards), not the exact
// title: "Weekly sync 2026-12-03" would otherwise never match next week. The generic "Call" has no proposal.
// Run: node --test tests/js/assign-meeting-rule.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const A = await import('../../kiply/web/views/assign.js');
const D = await import('../../kiply/web/assign_dialog.js');

const exact = { app: 'meeting', meeting_app: 'teams', meeting: 'Weekly sync 2026-12-03' };
const stable = { app: 'meeting', meeting: { op: 'glob', value: 'Weekly sync *' } };
const tree = {
  groups: [{
    app: 'meeting', label: 'Meetings', seconds: 5400, nodes: [
      { id: 'meeting|teams|Weekly sync 2026-12-03', label: 'Weekly sync 2026-12-03', seconds: 3600, unassigned_s: 3600, clause: exact, proposed_clause: stable, children: [] },
      { id: 'meeting|zoom|Call', label: 'Call', seconds: 1800, unassigned_s: 1800, clause: { app: 'meeting', meeting_app: 'zoom', meeting: 'Call' }, proposed_clause: null, children: [] },
    ],
  }],
};

test('selectionDescriptors carries the proposed clause of a meeting as ruleClause and keeps the exact clause', () => {
  const g = tree.groups[0];
  const sel = A.selectionDescriptors(tree, new Set([A.contextKey(g, g.nodes[0]), A.contextKey(g, g.nodes[1])]));
  assert.deepEqual(sel.descriptors[0].clause, exact);
  assert.deepEqual(sel.descriptors[0].ruleClause, stable);
  assert.equal('ruleClause' in sel.descriptors[1], false, 'the generic Call has no proposal');
  assert.equal(sel.generic, true);
});

test('a permanent rule sends the stable clause; a one-off assignment keeps the exact one', () => {
  const item = { clause: exact, ruleClause: stable };
  assert.deepEqual(D.clauseFor(item, true), stable);
  assert.deepEqual(D.clauseFor(item, false), exact);
  assert.deepEqual(D.clauseFor({ clause: exact, ruleClause: null }, true), exact);
});

test('the real dialog submits the stable clause for a permanent rule and the exact one when it is not remembered', async () => {
  const { installFetch, findAll, resetBody, fakeEvent } = await import('./view-fakedom.mjs');
  const { openAssignDialog } = await import('../../kiply/web/assign_dialog.js');
  const sent = [];
  installFetch({
    'POST /api/assign': (_q, body) => { sent.push(body); return { affected_s: 0, created_rule_ids: [], applied: [] }; },
  });
  const descriptor = { clause: exact, ruleClause: stable, label: 'Weekly sync 2026-12-03', seconds: 3600, checked: true };
  const wp = { id: 4217, key: 'APEX-17', subject: 'CSV export', project: 'atlas', can_log_time: true, in_scope: true };
  for (const persist of [true, false]) {
    resetBody();
    sent.length = 0;
    const done = openAssignDialog({ clauses: [descriptor], seconds: 3600, defaults: { wp, persist }, scope: { from: '2026-11-30', to: '2026-12-04' } });
    const form = findAll(document.body, (n) => n.tagName === 'FORM')[0];
    assert.ok(form, 'the dialog form is rendered');
    form.dispatchEvent(fakeEvent('submit'));
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(sent.length, 1, 'one request');
    assert.equal(sent[0].persist, persist);
    assert.deepEqual(sent[0].clauses, [persist ? stable : exact]);
    document.body.querySelector?.('dialog')?.close?.();
    await Promise.race([done, new Promise((r) => setTimeout(r, 50))]);
  }
});

test('the toast after assigning isolates the work package title so an open bidi override cannot reorder the sentence', async () => {
  const { installFetch, findAll, resetBody, fakeEvent } = await import('./view-fakedom.mjs');
  const { openAssignDialog } = await import('../../kiply/web/assign_dialog.js');
  installFetch({ 'POST /api/assign': () => ({ affected_s: 600, created_rule_ids: [4], applied: [] }) });
  resetBody();
  const wp = { id: 4217, key: 'APEX-17', subject: 'Queue \u202e subject', project: 'atlas', can_log_time: true, in_scope: true };
  openAssignDialog({ clauses: [{ clause: exact, label: 'x', seconds: 600, checked: true }], seconds: 600, defaults: { wp, persist: true }, scope: { from: '2026-11-30', to: '2026-12-04' } });
  findAll(document.body, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
  await new Promise((r) => setTimeout(r, 30));
  const toasts = findAll(document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'));
  assert.equal(toasts.length >= 1, true, 'a toast is shown');
  assert.ok(toasts[0].textContent.includes('assigned to \u2068APEX-17 Queue \u202e subject\u2069. A rule will keep doing this.'), toasts[0].textContent);
  for (const t of toasts) findAll(t, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0].click();
});

// Found in the browser: "Ignore selected as not work" on time from last week, with the rule starting this Monday, said
// "15m ignored." while the daemon had touched 0 s (affected_s: 0).
test('the result message does not claim time that the rule did not touch', async () => {
  const D2 = await import('../../kiply/web/assign_dialog.js');
  const wp = { id: 4217, key: 'APEX-17', subject: 'CSV export' };
  assert.match(D2.resultMessage({ affected_s: 0, created_rule_ids: [4] }, { action: 'ignore', seconds: 900 }), /^A rule was saved, but it covers none of the time you ticked/);
  assert.equal(D2.resultMessage({ affected_s: 600, created_rule_ids: [4] }, { action: 'ignore', seconds: 900 }), '10m ignored. A rule will keep doing this.');
  assert.equal(D2.resultMessage({ affected_s: 900, created_rule_ids: [] }, { action: 'assign', wp, seconds: 900 }), '15m assigned to \u2068APEX-17 CSV export\u2069.');
  assert.equal(D2.resultMessage({ created_rule_ids: [] }, { action: 'ignore', seconds: 900 }), '15m ignored.', 'an older daemon without affected_s keeps the ticked amount');
  assert.equal(D2.resultMessage({ affected_s: 0, created_rule_ids: [] }, { action: 'assign', wp, seconds: 900 }), 'No recorded time matched, so nothing was changed.', 'no rule and no time: nothing happened');
});
