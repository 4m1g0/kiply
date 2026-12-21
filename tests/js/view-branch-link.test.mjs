// "Link this branch to a work package" (kiply/web/branch_link.js) and the timeline's entry point.
// Run: node --test tests/js/view-branch-link.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const B = await import('../../kiply/web/branch_link.js');
const UI = await import('../../kiply/web/ui.js');

const ATLAS = '/home/u/projects/atlas';
const BRANCH = 'task/apex-17-export';
const WP17 = { id: 4217, key: 'APEX-17', subject: 'Add CSV export to reports', project: { id: 320, name: 'Apex Platform' } };
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const toasts = () => findAll(globalThis.document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'));
const dismissToasts = () => toasts().forEach((t) => findAll(t, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0].click());
const submit = (dlg) => findAll(dlg, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));

function routes(extra = {}) {
  const posted = [];
  const deleted = [];
  const calls = installFetch({
    'GET /api/op/work-packages/APEX-17': () => ({ work_package: WP17 }),
    'GET /api/op/work-packages': () => ({ work_packages: [] }),
    'POST /api/rules/preview': () => ({ seconds: 5400, days: { '2026-12-01': 5400 }, unpushed_days: 1 }),
    'POST /api/rules': (q, b) => { posted.push(b); return { rule: { id: 31, ...b } }; },
    'DELETE /api/rules/31': () => { deleted.push(31); return { deleted: 31 }; },
    ...extra,
  });
  return { calls, posted, deleted };
}

test('validLink, repoName and branchLinkBody', () => {
  assert.equal(B.validLink(null), null);
  assert.equal(B.validLink({ repo_path: 'atlas', branch: BRANCH }), null, 'the repository is an absolute path');
  assert.equal(B.validLink({ repo_path: ATLAS, branch: '' }), null);
  assert.deepEqual(B.validLink({ repo_path: ATLAS, branch: BRANCH, wp_hint: { kind: 'key', value: 'APEX-17<x>' } }), { repo_path: ATLAS, branch: BRANCH, wp_hint: null });
  assert.equal(B.repoName(ATLAS), 'atlas');
  const link = { repo_path: ATLAS, branch: BRANCH };
  assert.deepEqual(B.branchLinkBody(link, { id: 4217 }), {
    name: `Branch ${BRANCH}`, action: 'assign', wp: { id: 4217 }, until_branch: { repo_path: ATLAS, branch: BRANCH }, applies_from: null, applies_until: null,
  });
  assert.equal(B.branchLinkBody(link, { id: 4217 }, 'monday', '2026-12-03').applies_from, '2026-11-30');
});

test('branchLinkOf (ui.js): a work branch of a repository, never a default branch', () => {
  assert.deepEqual(UI.branchLinkOf({ app: 'vscode', branch: BRANCH, repo_path: ATLAS }), { repo_path: ATLAS, branch: BRANCH, wp_hint: null });
  for (const branch of ['main', 'master', 'dev', 'develop', 'Main']) assert.equal(UI.branchLinkOf({ branch, repo_path: ATLAS }), null, branch);
  assert.equal(UI.branchLinkOf({ branch: BRANCH }), null, 'no repository');
  assert.equal(UI.branchLinkOf(null), null);
});

test('the work package the branch name hints at is preselected; linking posts the branch rule and offers Undo', async () => {
  resetBody();
  const { posted, deleted, calls } = routes();
  const done = B.openBranchLinkDialog({ repo_path: ATLAS, branch: BRANCH, wp_hint: { kind: 'key', value: 'APEX-17' } }, { seconds: 5400 });
  await tick(40);
  const dlg = dialogs()[0];
  assert.match(dlg.textContent, /Link this branch to a work package/);
  assert.match(dlg.textContent, /Time on branch task\/apex-17-export of atlas \(1h 30m in this view\), in any app/);
  assert.match(dlg.textContent, /merged into the default branch of \/home\/u\/projects\/atlas or deleted/);
  assert.ok(calls.some((c) => c.path === '/api/op/work-packages/APEX-17'));
  assert.match(dlg.textContent, /Selected:.*APEX-17 Add CSV export to reports/s);
  await tick(350);
  assert.match(dlg.textContent, /This assigns 1h 30m over 1 unpushed day now/);
  const preview = calls.find((c) => c.path === '/api/rules/preview').body;
  assert.deepEqual(preview.clauses, [{ repo_path: ATLAS, branch: BRANCH }], 'no app: the branch in any app');
  submit(dlg);
  const res = await done;
  assert.equal(res.changed, true);
  assert.deepEqual(posted, [{ name: `Branch ${BRANCH}`, action: 'assign', wp: { id: 4217 }, until_branch: { repo_path: ATLAS, branch: BRANCH }, applies_from: null, applies_until: null }]);
  assert.equal(dialogs().length, 0);
  const t = toasts()[0];
  assert.match(t.textContent, /linked to/);
  findAll(t, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Undo')[0].click();
  await tick();
  assert.deepEqual(deleted, [31]);
  dismissToasts();
});

test('without a work package nothing is posted; "From Monday of this week" starts the rule there', async () => {
  resetBody();
  const { posted } = routes();
  const done = B.openBranchLinkDialog({ repo_path: ATLAS, branch: BRANCH, wp_hint: null });
  await tick();
  const dlg = dialogs()[0];
  submit(dlg);
  await tick();
  assert.match(dlg.textContent, /Choose the work package for this branch/);
  assert.equal(posted.length, 0);
  findAll(dlg, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  assert.deepEqual(await done, { changed: false, rule: undefined });

  resetBody();
  const again = routes();
  const done2 = B.openBranchLinkDialog({ repo_path: ATLAS, branch: BRANCH }, { candidates: [{ wp_id: 4217, wp_key: 'APEX-17', subject: 'Add CSV export to reports', score: 0.9 }] });
  await tick();
  const dlg2 = dialogs()[0];
  const monday = findAll(dlg2, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'radio' && n.parentNode.textContent.includes('From Monday of this week'))[0];
  monday.checked = true;
  monday.dispatchEvent(fakeEvent('change'));
  submit(dlg2);
  await done2;
  assert.equal(again.posted[0].applies_from, UI.mondayOf(UI.todayStr()));
  assert.deepEqual(again.posted[0].wp, { id: 4217 }, 'the suggestion candidate is preselected');
  assert.equal(again.calls.filter((c) => c.path.startsWith('/api/op/work-packages/')).length, 0, 'no hint lookup when a candidate is given');
  dismissToasts();
});

test('a refused link keeps the dialog open with the reason', async () => {
  resetBody();
  routes({ 'POST /api/rules': () => ({ __status: 400, json: { error: { code: 'bad_rule', message: 'main is a default branch, which is never merged into itself: link a work branch', details: {} } } }) });
  const done = B.openBranchLinkDialog({ repo_path: ATLAS, branch: BRANCH, wp_hint: { kind: 'key', value: 'APEX-17' } });
  await tick(40);
  const dlg = dialogs()[0];
  submit(dlg);
  await tick();
  assert.match(dlg.textContent, /is a default branch/);
  assert.equal(dialogs().length, 1);
  findAll(dlg, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  assert.equal((await done).changed, false);
});
