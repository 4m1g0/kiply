// Rules view: rule health (summary line, filter, problems), suggest-only rules and "Link this branch" rules.
// Run: node --test tests/js/view-rules-health.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const R = await import('../../kiply/web/views/rules.js');

const WP = { id: 4217, key: 'APEX-17', subject: 'Add CSV export to reports', project_name: 'Apex Platform' };
const rule = (id, name, extra = {}) => ({
  id, name, enabled: true, action: 'assign', priority: 0, activity_id: null, comment: null, applies_from: null, applies_until: null,
  origin: 'manual', wp: WP, until_branch: null, clauses: [{ app: 'vscode', project: 'atlas' }], stats: { seconds_30d: 3600, last_matched_ts: null }, warnings: [], ...extra,
});
const UB = { repo_path: '/home/u/projects/atlas', branch: 'task/apex-17-export', base_tip: null, base_merged: null, ended_at: null, end_reason: null };
const LIST = {
  rules: [
    rule(1, 'Atlas work'),
    rule(2, 'Typo rule', { clauses: [{ app: 'vscode', project: 'atlsa' }] }),
    rule(3, 'Old atlas', { priority: -1 }),
    rule(4, 'Export branch', { origin: 'branch', clauses: [{ repo_path: UB.repo_path, branch: UB.branch }], until_branch: UB }),
    rule(5, 'Harbor suggestions', { action: 'suggest', clauses: [{ app: 'vscode', project: 'harbor' }] }),
  ],
};
const entry = (id, status, problems = [], extra = {}) => ({
  id, status, problems, matched_s: 3600, won_s: 3600, decided_s: 3600, taken_s: 0, pushed_s: 0, last_matched_day: '2026-12-01', taken_by: [], overlaps: [], ...extra,
});
const HEALTH = {
  from: '2026-11-04', to: '2026-12-03', days: 30,
  summary: { rules: 5, attention: 2, problems: { never_matched: 1, shadowed: 1 } },
  rules: [
    entry(1, 'ok', [], { overlaps: [{ rule_id: 3, seconds: 3600, wins_s: 3600 }] }),
    entry(2, 'attention', [{ code: 'never_matched', severity: 'warn', text: 'never matched any recorded time' }], { matched_s: 0, last_matched_day: null }),
    entry(3, 'attention', [{ code: 'shadowed', severity: 'warn', text: 'shadowed: everything it matches goes to rule #1 (Atlas work)' }], { decided_s: 0, taken_s: 3600 }),
    entry(4, 'ok'),
    entry(5, 'info', [{ code: 'no_match_30d', severity: 'info', text: 'no match in the last 30 days' }]),
  ],
};

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

async function mount(routes = {}) {
  resetBody();
  const calls = installFetch({
    'GET /api/rules': () => LIST, 'GET /api/rules/health': () => HEALTH, 'GET /api/op/activities': () => ({ activities: [] }),
    'GET /api/op/work-packages': () => ({ work_packages: [] }), ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await R.default.render(container, { sub: [] });
  await tick();
  return { container, calls };
}

const names = (root) => findAll(root, (n) => n.tagName === 'TD' && n.getAttribute('data-label') === 'Name').map((n) => findAll(n, (x) => x.tagName === 'DIV')[0].textContent.trim());
const press = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === text)[0].click();
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const alertTexts = (root) => findAll(root, (n) => n.getAttribute('role') === 'alert').map((n) => n.textContent.trim()).filter(Boolean);

test('targetText and appliesText name suggest-only rules and branch links', () => {
  assert.equal(R.targetText(LIST.rules[4]), 'Suggest APEX-17 Add CSV export to reports');
  assert.equal(R.appliesText(LIST.rules[3]), 'until task/apex-17-export is merged or deleted');
  assert.equal(R.appliesText({ ...LIST.rules[3], applies_from: '2026-11-30' }), 'from Mon 30 Nov 2026 until task/apex-17-export is merged or deleted');
  const ended = { ...LIST.rules[3], applies_until: '2026-12-02', until_branch: { ...UB, ended_at: 1, end_reason: 'merged' } };
  assert.equal(R.appliesText(ended), 'until Wed 2 Dec 2026 (task/apex-17-export was merged)');
  assert.equal(R.appliesText(LIST.rules[0]), 'all history');
});

test('the health arrives after the list: a summary line, a badge and the problems of each rule', async () => {
  const { container, calls } = await mount();
  try {
    assert.equal(calls.filter((c) => c.path === '/api/rules/health').length, 1);
    assert.deepEqual(calls.find((c) => c.path === '/api/rules/health').query, {}, 'cached work package data unless asked');
    const text = container.textContent;
    assert.match(text, /2 rules need attention/);
    assert.match(text, /never matched any recorded time/);
    assert.match(text, /shadowed: everything it matches goes to rule #1 \(Atlas work\)/);
    assert.match(text, /no match in the last 30 days/);
    assert.match(text, /Also matched by "⁨Old atlas⁩" \(1h 00m, this rule wins 1h 00m\)/);
    assert.equal(findAll(container, (n) => n.textContent === 'Needs attention' && (n.attrs.get('class') || '').includes('badge')).length, 2);
    assert.match(text, /Suggest only/);
    assert.match(text, /until task\/apex-17-export is merged or deleted/);
    assert.match(text, /branch link/);
  } finally {
    R.default.destroy();
  }
});

test('"Show them" filters the table to the rules that need attention', async () => {
  const { container } = await mount();
  try {
    assert.equal(names(container).length, 5);
    press(container, 'Show them');
    assert.deepEqual(names(container).sort(), ['Old atlas', 'Typo rule']);
    const select = findAll(container, (n) => n.tagName === 'SELECT' && n.getAttribute('aria-label') === 'Filter rules')[0];
    assert.equal(select.value, 'attention');
    select.value = 'suggest';
    select.dispatchEvent(fakeEvent('change'));
    assert.deepEqual(names(container), ['Harbor suggestions']);
  } finally {
    R.default.destroy();
  }
});

test('"Check work packages with OpenProject" asks for a fresh read', async () => {
  const { container, calls } = await mount();
  try {
    press(container, 'Check work packages with OpenProject');
    await tick();
    assert.deepEqual(calls.filter((c) => c.path === '/api/rules/health').map((c) => c.query), [{}, { refresh: '1' }]);
  } finally {
    R.default.destroy();
  }
});

test('no health (older daemon, error): the table still works and says so quietly', async () => {
  const { container } = await mount({ 'GET /api/rules/health': () => ({ __status: 500, json: { error: { code: 'internal', message: 'x', details: {} } } }) });
  try {
    assert.equal(names(container).length, 5);
    assert.match(container.textContent, /Rule health is not available right now/);
    assert.doesNotMatch(container.textContent, /need attention/);
  } finally {
    R.default.destroy();
  }
});

test('all healthy: one quiet line, no attention filter button', async () => {
  const healthy = { ...HEALTH, summary: { rules: 5, attention: 0, problems: {} }, rules: HEALTH.rules.map((h) => ({ ...h, status: 'ok', problems: [] })) };
  const { container } = await mount({ 'GET /api/rules/health': () => healthy });
  try {
    assert.match(container.textContent, /No rule needs attention \(last 30 days\)/);
    assert.equal(findAll(container, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Show them').length, 0);
  } finally {
    R.default.destroy();
  }
});

test('a new suggest-only rule needs a work package and is created with action "suggest"', async () => {
  const posted = [];
  const wps = { work_packages: [{ id: 4217, key: 'APEX-17', subject: 'Add CSV export to reports' }] };
  const { container } = await mount({ 'GET /api/op/work-packages': () => wps, 'POST /api/rules': (q, b) => { posted.push(b); return { rule: rule(9, 'new') }; } });
  try {
    press(container, 'Add rule');
    const dlg = dialogs()[0];
    const radio = findAll(dlg, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'radio' && n.parentNode.textContent.includes('Suggest only'))[0];
    radio.checked = true;
    radio.dispatchEvent(fakeEvent('change'));
    assert.match(dlg.textContent, /offered in the Assign view as a suggestion/);
    const value = findAll(dlg, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === 'Value')[0];
    value.value = 'vscode';
    value.dispatchEvent(fakeEvent('input'));
    findAll(dlg, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
    await tick();
    assert.deepEqual(alertTexts(dlg), ['Choose the work package to suggest.']);
    assert.equal(posted.length, 0);
    await tick(30);
    const wpRadio = findAll(dlg, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'radio' && String(n.value) === '4217')[0];
    wpRadio.checked = true;
    wpRadio.dispatchEvent(fakeEvent('change'));
    findAll(dlg, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
    await tick();
    assert.equal(posted.length, 1);
    assert.equal(posted[0].action, 'suggest');
    assert.deepEqual(posted[0].wp, { id: 4217 });
    for (const t of findAll(globalThis.document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'))) {
      findAll(t, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0].click(); // clears its timer
    }
  } finally {
    R.default.destroy();
  }
});

test('editing a branch link says when it ends', async () => {
  const { container } = await mount();
  try {
    findAll(container, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Edit rule Export branch')[0].click();
    const dlg = dialogs()[0];
    assert.match(dlg.textContent, /stops applying by itself when branch task\/apex-17-export of \/home\/u\/projects\/atlas is merged into the default branch or deleted/);
    findAll(dlg, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  } finally {
    R.default.destroy();
  }
});
