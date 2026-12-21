// The Suggestions tab of the assign dialog must list the strongest candidates of the selected contexts.
// Found with the real daemon: its suggestion clause carries the branch ({app, project, branch}) while the selected context is
// {app, project}; comparing clauses for equality dropped APEX-17 (0.99) and listed three 30 % guesses instead.
// Run: node --test tests/js/dialog-suggestions.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { installDom } from './ui-dom-stub.mjs';

const dom = installDom();
test.after(() => dom.restore());
const A = await import('../../kiply/web/assign_dialog.js');

const cand = (id, score) => ({ wp_id: id, wp_key: `K-${id}`, score });
const ATLAS = { app: 'vscode', project: 'atlas' };
const items = [{ clause: ATLAS, label: 'atlas' }];

test('a suggestion whose clause extends the selected context is related, and so is the reverse', () => {
  assert.equal(A.clausesRelated(ATLAS, { ...ATLAS, branch: 'task/apex-17' }), true);
  assert.equal(A.clausesRelated({ ...ATLAS, branch: 'x' }, ATLAS), true);
  assert.equal(A.clausesRelated(ATLAS, { app: 'vscode', project: 'harbor' }), false);
  assert.equal(A.clausesRelated(ATLAS, { app: 'VSCode', project: 'ATLAS' }), true, 'text is compared without case');
  assert.equal(A.clausesRelated({ app: 'chrome', url: { op: 'prefix', value: 'a/b' } }, { app: 'chrome', url: { op: 'contains', value: 'a/b' } }), false);
});

test('the branch-specific strong candidate is listed first, next to the weak ones of the plain context', () => {
  const suggestions = [
    { clause: { ...ATLAS, branch: 'task/apex-17' }, candidates: [cand(4217, 0.99)] },
    { clause: ATLAS, candidates: [cand(2003, 0.3), cand(4217, 0.2)] },
    { clause: { app: 'vscode', project: 'harbor' }, candidates: [cand(4218, 0.95)] },
  ];
  const out = A.suggestionCandidates(suggestions, items);
  assert.deepEqual(out.map((c) => [c.wp_id, c.score]), [[4217, 0.99], [2003, 0.3]]);
});

test('without a related suggestion the suggestions of the same app are offered, blocks are never candidates', () => {
  const suggestions = [
    { clause: { app: 'vscode', project: 'harbor' }, candidates: [cand(4218, 0.95)] },
    { kind: 'block', clause: ATLAS, candidates: [cand(9, 1)] },
    { clause: { app: 'chrome', domain: 'github.com' }, candidates: [cand(5, 0.9)] },
  ];
  assert.deepEqual(A.suggestionCandidates(suggestions, items).map((c) => c.wp_id), [4218]);
  assert.deepEqual(A.suggestionCandidates([], items), []);
  assert.deepEqual(A.suggestionCandidates(null, items), []);
});

test('the list is capped', () => {
  const many = [{ clause: ATLAS, candidates: Array.from({ length: 30 }, (_, i) => cand(i + 1, i / 100)) }];
  assert.equal(A.suggestionCandidates(many, items).length, 12);
});

test('"Monday of this week" is the Monday of the END of the viewed range (as Accept N suggestions does)', () => {
  // range Fri 20 Nov .. Fri 4 Dec 2026: the start's Monday is 16 Nov, the end's is 30 Nov
  assert.equal(A.viewedMonday({ from: '2026-11-20', to: '2026-12-04' }, '2026-12-04'), '2026-11-30');
  assert.equal(A.viewedMonday({ from: '2026-12-02', to: '2026-12-02' }, '2026-12-04'), '2026-11-30');
  assert.equal(A.viewedMonday({ from: '2026-12-06', to: '2026-12-06' }, '2026-12-04'), '2026-11-30', 'a Sunday belongs to the week that started on Monday');
  assert.equal(A.viewedMonday(null, '2026-12-04'), '2026-11-30');
  assert.equal(A.viewedMonday({ from: '2026-12-02' }, '2026-12-10'), '2026-11-30');
});

test('the impact sentence counts the EARLIER days, not the viewed day too', () => {
  // the daemon lists today among the days of the preview and counts it in unpushed_days
  const r = { seconds: 38000, days: { '2026-11-25': 3600, '2026-11-26': 7200, '2026-11-27': 0, '2026-12-04': 1980 }, unpushed_days: 4 };
  assert.equal(A.impactSentence(r, '2026-12-04'), 'This rule also assigns 33m today and 3h 00m over 2 earlier unpushed days.');
  assert.equal(A.impactSentence({ days: { '2026-11-25': 3600 }, unpushed_days: 1 }, '2026-12-04'), 'This rule also assigns 1h 00m over 1 earlier unpushed day.');
  assert.equal(A.impactSentence({ days: { '2026-12-04': 600 }, unpushed_days: 1 }, '2026-12-04'), 'This rule also assigns 10m today.');
  assert.match(A.impactSentence({ days: {}, unpushed_days: 0 }, '2026-12-04'), /does not match any recorded time yet/);
  assert.match(A.impactSentence(null, '2026-12-04'), /does not match any recorded time yet/);
});
