// Assign view: suggestions of suggest-only rules (kind "rule") and "Link branch…" on branch rows and suggestions.
// Run: node --test tests/js/assign-suggest-rule.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const A = await import('../../kiply/web/views/assign.js');
const UI = await import('../../kiply/web/ui.js');

const ATLAS = '/home/u/projects/atlas';
const BRANCH = 'task/apex-17-export';
const LINK = { repo_path: ATLAS, branch: BRANCH, wp_hint: { kind: 'key', value: 'APEX-17' } };
const T0 = 1764576000; // 2025-12-01 09:00 local, any fixed instant

function tree() {
  return {
    from: '2026-11-30',
    to: '2026-12-02',
    groups: [{
      app: 'vscode', label: 'VS Code', seconds: 7200, assigned_s: 0, unassigned_s: 7200, ignored_s: 0, pushed_s: 0,
      nodes: [{
        id: 'vscode|project=atlas', level: 'context', label: 'atlas', ctx_key: 'vscode|project=atlas', track: 'foreground', seconds: 7200, assigned_s: 0, unassigned_s: 7200, ignored_s: 0, pushed_s: 0,
        clause: { app: 'vscode', project: 'atlas' }, assignment: null,
        children: [
          { id: 'b1', level: 'detail', label: BRANCH, seconds: 6000, assigned_s: 0, unassigned_s: 6000, ignored_s: 0, clause: { app: 'vscode', project: 'atlas', branch: BRANCH }, assignment: null, children: [], branch_link: LINK },
          { id: 'b2', level: 'detail', label: 'main', seconds: 1200, assigned_s: 0, unassigned_s: 1200, ignored_s: 0, clause: { app: 'vscode', project: 'atlas', branch: 'main' }, assignment: null, children: [] },
        ],
      }],
    }],
  };
}

const cand = (id, score, key) => ({ wp_id: id, wp_key: key, subject: `Subject ${id}`, score, reasons: ['reason'] });
const ranges = [{ start: T0, end: T0 + 1200, track: 'foreground' }, { start: T0 + 1800, end: T0 + 2400, track: 'foreground' }];
const ruleItem = () => ({
  kind: 'rule', id: 'r1', rule_id: 7, rule_name: 'APEX-17 export', ctx_key: 'vscode|project=atlas', label: 'VS Code · atlas',
  clause: { app: 'vscode', project: 'atlas', repo_path: ATLAS, branch: BRANCH }, track: 'foreground', seconds: 1800, permanent: false, strong: false,
  candidates: [cand(4217, 0.95, 'APEX-17')], days: { '2026-12-01': 1800 }, ranges,
});
const contextItem = () => ({
  kind: 'context', id: 'c1', ctx_key: 'terminal|cwd=/x', label: 'Terminal · atlas', clause: { app: 'terminal', cwd: ATLAS }, seconds: 900, strong: true,
  candidates: [cand(4218, 0.9, 'APEX-18')], branch_link: { repo_path: ATLAS, branch: 'task/apex-18', wp_hint: null },
});

function setup() {
  resetBody();
  UI.state.range = { from: '2026-11-30', to: '2026-12-02' };
  A._filters.unassignedOnly = false;
  A._filters.search = '';
  A._filters.minMinutes = 0;
  const posts = [];
  const calls = installFetch({
    'GET /api/activities': () => tree(),
    'GET /api/suggestions': () => ({ suggestions: [ruleItem(), contextItem()] }),
    'POST /api/assign': (q, body) => { posts.push(['assign', body]); return { created_rule_ids: [], created_manual_ids: [posts.length * 10], replaced: [], affected_s: 1800, warnings: [] }; },
    'POST /api/assign/undo': (q, body) => { posts.push(['undo', body]); return { ok: true }; },
    'POST /api/rules/preview': () => ({ seconds: 900, days: { '2026-12-01': 900 }, unpushed_days: 1 }),
  });
  const cap = { assign: [], links: [], toasts: [], confirms: [], announce: 0 };
  Object.assign(A.deps, {
    openAssignDialog: async (a) => { cap.assign.push(a); return { changed: false }; },
    openBranchLinkDialog: async (link, opts) => { cap.links.push([link, opts]); return { changed: false }; },
    confirmDialog: async (a) => { cap.confirms.push(a); return true; },
    toast: (m, o) => { cap.toasts.push([m, o]); return { dismiss() {} }; },
    announceChange: () => { cap.announce += 1; },
  });
  return { calls, posts, cap };
}

async function mount() {
  const ctx = setup();
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await A.default.render(container, {});
  return { ...ctx, container, view: A.default, section: container.querySelector('section[aria-label="Suggestions"]') };
}

const buttons = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === label);
const settle = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const rowOf = (section, text) => findAll(section, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('as-sug') && n.textContent.includes(text))[0];

test('splitSuggestions keeps a suggest-only rule\'s suggestions apart, out of the bulk accept', () => {
  const out = A.splitSuggestions({ suggestions: [ruleItem(), contextItem(), { ...ruleItem(), id: 'r2', ranges: [] }] });
  assert.deepEqual(out.fromRules.map((x) => [x.s.id, x.cand.wp_id]), [['r1', 4217]], 'a rule suggestion without ranges cannot be accepted: dropped');
  assert.deepEqual(out.acceptable.map((x) => x.s.id), ['c1']);
  assert.deepEqual(out.others, []);
});

test('ruleAcceptBodies: exactly the ranges, as day assignments, in runs the API accepts', () => {
  const many = Array.from({ length: 2500 }, (_, i) => ({ start: T0 + i * 10, end: T0 + i * 10 + 5, track: 'foreground' }));
  const bodies = A.ruleAcceptBodies({ ranges: many }, { wp_id: 4217 });
  assert.deepEqual(bodies.map((b) => b.ranges.length), [1000, 1000, 500]);
  assert.deepEqual(Object.keys(bodies[0]).sort(), ['action', 'activity_id', 'comment', 'persist', 'ranges', 'wp']);
  assert.equal(bodies[0].persist, false);
  assert.deepEqual(A.ruleAcceptBodies({ ranges: [{ start: 5, end: 5 }, { start: 1, end: 2 }] }, { wp_id: 1 })[0].ranges, [{ start: 1, end: 2, track: 'any' }]);
});

test('render: the rule\'s suggestion is listed under its own heading and the bulk accept does not count it', async () => {
  const { section, view } = await mount();
  try {
    assert.ok(section.textContent.includes('From your suggest-only rules'));
    assert.ok(section.textContent.includes('Rule "APEX-17 export" suggests it'));
    assert.equal(buttons(section, 'Accept 1 suggestion ≥ 0.8').length, 1, 'only the context suggestion is in the bulk accept');
  } finally {
    view.destroy();
  }
});

test('render: Accept assigns exactly the rule\'s time ranges (no rule is made) and offers Undo', async () => {
  const { section, view, posts, cap } = await mount();
  try {
    buttons(rowOf(section, 'APEX-17 export'), 'Accept')[0].click();
    await settle();
    assert.equal(posts.length, 1);
    assert.deepEqual(posts[0][1], { action: 'assign', wp: { id: 4217 }, persist: false, ranges, activity_id: null, comment: null });
    assert.ok(cap.announce >= 1);
    const t = cap.toasts.find(([, o]) => o && o.actionLabel === 'Undo');
    assert.ok(t, 'an Undo toast');
    await t[1].onAction();
    assert.deepEqual(posts.at(-1), ['undo', { created_rule_ids: [], created_manual_ids: [10], replaced: [] }]);
  } finally {
    view.destroy();
  }
});

test('render: Choose… on the rule\'s suggestion opens the dialog on that time, without "remember"', async () => {
  const { section, view, cap } = await mount();
  try {
    buttons(rowOf(section, 'APEX-17 export'), 'Choose…')[0].click();
    await settle();
    const a = cap.assign.at(-1);
    assert.deepEqual(a.ranges, ranges);
    assert.equal(a.defaults.persist, false);
    assert.equal(a.defaults.wp.wp_id, 4217);
  } finally {
    view.destroy();
  }
});

test('render: "Link branch…" on a suggestion of one branch passes the branch and the candidate', async () => {
  const { section, view, cap } = await mount();
  try {
    const row = rowOf(section, 'Terminal · atlas');
    buttons(row, 'Link branch…')[0].click();
    await settle();
    assert.deepEqual(cap.links.at(-1), [contextItem().branch_link, { seconds: 900, candidates: [contextItem().candidates[0]] }]);
    assert.equal(buttons(rowOf(section, 'APEX-17 export'), 'Link branch…').length, 0, 'no branch_link, no button');
  } finally {
    view.destroy();
  }
});

test('render: a branch row of the tree offers "Link branch…" (and the default branch does not)', async () => {
  const { container, view, cap } = await mount();
  try {
    const tree = container.querySelector('section[aria-label="Activities"]');
    findAll(tree, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Expand atlas')[0].click();
    const links = findAll(tree, (n) => n.tagName === 'BUTTON' && (n.getAttribute('aria-label') || '').startsWith('Link branch'));
    assert.deepEqual(links.map((b) => b.getAttribute('aria-label')), [`Link branch ${BRANCH} to a work package`]);
    links[0].click();
    await settle();
    assert.deepEqual(cap.links.at(-1), [LINK, { seconds: 6000, candidates: null }]);
  } finally {
    view.destroy();
  }
});
