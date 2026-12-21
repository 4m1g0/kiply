// Assign view: filter/selection/suggestion logic and a render test against fake fetch + fake DOM.
// Run: node --test tests/js/view-assign.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const A = await import('../../kiply/web/views/assign.js');
const UI = await import('../../kiply/web/ui.js');

const clause = (o) => ({ app: 'vscode', ...o });

function tree() {
  return {
    from: '2026-11-30',
    to: '2026-12-02',
    groups: [
      {
        app: 'vscode', label: 'VS Code', seconds: 9000, assigned_s: 3000, unassigned_s: 6000, ignored_s: 0, pushed_s: 0,
        nodes: [
          {
            id: 'vscode|project=atlas', level: 'context', label: 'atlas', ctx_key: 'vscode|project=atlas', track: 'foreground', seconds: 7200, assigned_s: 3000, unassigned_s: 4200, ignored_s: 0, pushed_s: 0,
            clause: clause({ project: 'atlas' }), assignment: { source: 'rule', rule_id: 3, wp_id: 1234, wp_label: '#1234 Queue', mixed: false },
            children: [
              { id: 'b1', level: 'detail', label: 'branch task/apex-17', seconds: 3000, assigned_s: 3000, unassigned_s: 0, ignored_s: 0, clause: clause({ project: 'atlas', branch: 'task/apex-17' }), assignment: { source: 'rule', rule_id: 3, wp_id: 1234, wp_label: '#1234 Queue' }, children: [] },
              { id: 'b2', level: 'detail', label: 'branch task/apex-18', seconds: 4200, assigned_s: 0, unassigned_s: 4200, ignored_s: 0, clause: clause({ project: 'atlas', branch: 'task/apex-18' }), assignment: null, children: [] },
              { id: 'b3', level: 'detail', label: 'branch tiny', seconds: 30, clause: clause({ project: 'atlas', branch: 'tiny' }), assignment: null, children: [] },
            ],
          },
          { id: 'vscode|project=harbor', level: 'context', label: 'harbor', ctx_key: 'vscode|project=harbor', seconds: 1800, assigned_s: 0, unassigned_s: 1800, ignored_s: 0, clause: clause({ project: 'harbor' }), assignment: null, children: [] },
          { id: 'vscode|project=tiny', level: 'context', label: 'scratch', ctx_key: 'vscode|project=tiny', seconds: 60, assigned_s: 0, unassigned_s: 60, ignored_s: 0, clause: clause({ project: 'scratch' }), assignment: null, children: [] },
        ],
      },
      {
        app: 'chrome', label: 'Chrome', seconds: 3000, assigned_s: 0, unassigned_s: 0, ignored_s: 3000, pushed_s: 0,
        nodes: [
          { id: 'chrome|domain=youtube.com', level: 'context', label: 'youtube.com', ctx_key: 'chrome|domain=youtube.com', seconds: 3000, assigned_s: 0, unassigned_s: 0, ignored_s: 3000, clause: { app: 'chrome', domain: 'youtube.com' }, assignment: { source: 'rule', rule_id: 9, action: 'ignore' }, children: [] },
        ],
      },
      {
        app: 'meeting', label: 'Meetings', seconds: 4000, assigned_s: 0, unassigned_s: 4000, ignored_s: 0,
        nodes: [
          { id: 'meeting|teams|Call', level: 'context', label: 'Meeting · Call', ctx_key: 'meeting|teams|Call', track: 'meeting', seconds: 1000, assigned_s: 0, unassigned_s: 1000, ignored_s: 0, clause: { app: 'meeting', meeting: 'Call' }, assignment: null, children: [] },
          { id: 'meeting|teams|Weekly sync', level: 'context', label: 'Meeting · Weekly sync', ctx_key: 'meeting|teams|Weekly sync', track: 'meeting', weak: true, seconds: 3000, assigned_s: 1000, unassigned_s: 1000, ignored_s: 1000, clause: { app: 'meeting', meeting: { op: 'contains', value: 'Weekly sync' } }, assignment: { mixed: true }, children: [] },
        ],
      },
    ],
  };
}

const cand = (id, score, key = `K-${id}`) => ({ wp_id: id, wp_key: key, subject: `Subject ${id}`, score, reasons: ['branch matches', 'commit at 11:42', 'third'] });
const sugg = () => ({
  suggestions: [
    { ctx_key: 'a', label: 'VS Code · atlas', clause: clause({ project: 'atlas' }), seconds: 5400, strong: true, candidates: [cand(1301, 0.5), cand(1234, 0.9)] },
    { ctx_key: 'b', label: 'Terminal · atlas', clause: { app: 'terminal', cwd: '/n' }, seconds: 1800, strong: true, candidates: [cand(1234, 0.85)] },
    { ctx_key: 'c', label: 'Chrome · github.com', clause: { app: 'chrome', domain: 'github.com' }, seconds: 900, strong: false, candidates: [cand(1301, 0.6)] },
    { ctx_key: 'd', label: 'No candidates', clause: { app: 'x', y: 'z' }, seconds: 400, candidates: [] },
    { kind: 'block', start: 1764745000, end: 1764748600, title: 'Dentist <i>x</i>' },
    { ctx_key: 'e', label: 'No clause', clause: {}, seconds: 400, candidates: [cand(1, 0.99)] },
  ],
});

// ------------------------------------------------------------------------------------------ pure logic

test('nodeBadge: counters decide, with unassigned / assigned / pushed / ignored / mixed', () => {
  const t = tree();
  const [atlas, harbor] = t.groups[0].nodes;
  assert.deepEqual(A.nodeBadge(atlas), { kind: 'mixed', text: 'Mixed' }); // 3000 assigned + 4200 unassigned
  assert.deepEqual(A.nodeBadge(harbor), { kind: 'unassigned', text: 'Unassigned' });
  assert.deepEqual(A.nodeBadge(t.groups[1].nodes[0]), { kind: 'ignored', text: 'Ignored' });
  assert.deepEqual(A.nodeBadge(t.groups[2].nodes[1]), { kind: 'mixed', text: 'Mixed' }); // the flag wins
  const assigned = { seconds: 100, assigned_s: 100, unassigned_s: 0, ignored_s: 0, pushed_s: 0, assignment: { wp_label: '#12 Thing' } };
  assert.deepEqual(A.nodeBadge(assigned), { kind: 'assigned', text: '→ #12 Thing' });
  assert.deepEqual(A.nodeBadge({ ...assigned, pushed_s: 100 }), { kind: 'pushed', text: 'Pushed → #12 Thing' });
  assert.deepEqual(A.nodeBadge({ ...assigned, assignment: { wp_id: 5 } }), { kind: 'assigned', text: '→ #5' });
  // detail nodes without counters fall back to the assignment object
  assert.equal(A.nodeBadge({ assignment: null }).kind, 'unassigned');
  assert.equal(A.nodeBadge({ assignment: { action: 'ignore' } }).kind, 'ignored');
  assert.equal(A.nodeBadge({ assignment: { wp_label: '#1' } }).text, '→ #1');
});

test('isGenericCallNode only flags the bare Call meeting', () => {
  const g = { app: 'meeting' };
  assert.equal(A.isGenericCallNode(g, { label: 'Meeting · Call' }), true);
  assert.equal(A.isGenericCallNode(g, { label: 'Call' }), true);
  assert.equal(A.isGenericCallNode(g, { label: 'Meeting · Call with Ana' }), false);
  assert.equal(A.isGenericCallNode({ app: 'vscode' }, { label: 'Call' }), false);
});

test('filterTree: minimum duration hides short contexts and details and counts what it hid', () => {
  const f = A.filterTree(tree(), { minSeconds: 120 });
  const atlas = f.groups[0].rows[0];
  assert.deepEqual(f.groups[0].rows.map((r) => r.node.label), ['atlas', 'harbor']);
  assert.equal(f.hiddenShort, 1);
  assert.deepEqual(atlas.children.map((c) => c.node.label), ['branch task/apex-17', 'branch task/apex-18'], 'a 30 s detail is hidden too');
  const all = A.filterTree(tree(), { minSeconds: 0 });
  assert.equal(all.groups[0].rows.length, 3);
  assert.equal(all.hiddenShort, 0);
  assert.equal(all.groups[0].rows[0].children.length, 3);
});

test('filterTree: unassigned only drops fully assigned and ignored rows, details included', () => {
  const f = A.filterTree(tree(), { unassignedOnly: true });
  assert.deepEqual(f.groups.map((g) => g.group.app), ['vscode', 'meeting'], 'the ignored-only Chrome group disappears');
  const atlas = f.groups[0].rows[0];
  assert.deepEqual(atlas.children.map((c) => c.node.label), ['branch task/apex-18', 'branch tiny']);
});

test('filterTree: search matches labels (and keys), opens rows whose children match, keeps self-matches whole', () => {
  const f = A.filterTree(tree(), { search: 'apex-18' });
  assert.equal(f.groups.length, 1);
  const row = f.groups[0].rows[0];
  assert.equal(row.node.label, 'atlas');
  assert.equal(row.forceOpen, true);
  assert.deepEqual(row.children.map((c) => c.node.label), ['branch task/apex-18']);
  const self = A.filterTree(tree(), { search: 'ATLAS' });
  assert.equal(self.groups[0].rows[0].forceOpen, false);
  assert.equal(self.groups[0].rows[0].children.length, 3, 'a matching context keeps all its details');
  const group = A.filterTree(tree(), { search: 'chrome' });
  assert.deepEqual(group.groups.map((g) => g.group.app), ['chrome'], 'the group label matches');
  assert.equal(A.filterTree(tree(), { search: 'zzz' }).groups.length, 0);
  assert.equal(A.filterTree(null, {}).groups.length, 0);
});

test('visibleContextKeys lists context rows only', () => {
  const keys = A.visibleContextKeys(A.filterTree(tree(), { minSeconds: 120 }));
  assert.deepEqual(keys, ['vscode|vscode|project=atlas', 'vscode|vscode|project=harbor', 'chrome|chrome|domain=youtube.com', 'meeting|meeting|teams|Call', 'meeting|meeting|teams|Weekly sync']);
});

test('selectionDescriptors: ticking every child of a domain selects as much time as ticking the domain itself', () => {
  const gh = { app: 'chrome', domain: 'github.com' };
  const node = (id, label, seconds, extra = {}) => ({ id, level: 'detail', label, seconds, assigned_s: 0, unassigned_s: seconds, ignored_s: 0, clause: gh, assignment: null, children: [], ...extra });
  const t = { from: '2026-12-01', to: '2026-12-01', groups: [{
    app: 'chrome', label: 'Chrome', seconds: 1200, assigned_s: 0, unassigned_s: 1200, ignored_s: 0, pushed_s: 0,
    nodes: [{
      id: 'chrome|domain=github.com', level: 'context', label: 'github.com', ctx_key: 'chrome|domain=github.com', seconds: 1200, assigned_s: 0, unassigned_s: 1200, ignored_s: 0, clause: gh, assignment: null,
      children: [
        node('url=github.com/AcmeLabs/web-portal', 'AcmeLabs/web-portal', 300, { clause: { ...gh, url: { op: 'prefix', value: 'github.com/AcmeLabs/web-portal' } } }),
        node('url=github.com/robinlee/notes', 'robinlee/notes', 180, { clause: { ...gh, url: { op: 'prefix', value: 'github.com/robinlee/notes' } } }),
        node('url=github.com', '/', 140, { clause: { ...gh, url: { op: 'equals', value: 'github.com' } } }),
        node('url=github.com/*', 'Long or masked paths', 480, { clause: { ...gh, url: { op: 'prefix', value: 'github.com/*' } } }),
        node('chrome|domain=github.com > (everything else)', 'Everything else', 100, { residual: true }),
      ],
    }],
  }] };
  const ctx = A.contextKey(t.groups[0], t.groups[0].nodes[0]);
  const all = new Set(t.groups[0].nodes[0].children.map((c, i) => A.detailKey(t.groups[0], t.groups[0].nodes[0], c, i)));
  const children = A.selectionDescriptors(t, all);
  const domain = A.selectionDescriptors(t, new Set([ctx]));
  assert.equal(children.seconds, domain.seconds, 'the children add up to the domain');
  assert.equal(children.unassigned, domain.unassigned);
  assert.equal(children.descriptors.length, 5);
});

test('selectionDescriptors: contexts and details, a ticked context swallows its details, totals, generic Call', () => {
  const t = tree();
  const g = t.groups[0];
  const ck = A.contextKey(g, g.nodes[0]);
  const dk = A.detailKey(g, g.nodes[0], g.nodes[0].children[1], 1);
  const both = A.selectionDescriptors(t, new Set([ck, dk]));
  assert.equal(both.descriptors.length, 1, 'the detail is redundant when its context is ticked');
  assert.deepEqual(both.descriptors[0], { clause: clause({ project: 'atlas' }), label: 'atlas', seconds: 7200, checked: true });
  assert.equal(both.seconds, 7200);
  assert.equal(both.unassigned, 4200);
  const detailOnly = A.selectionDescriptors(t, new Set([dk]));
  assert.deepEqual(detailOnly.descriptors.map((d) => d.label), ['branch task/apex-18']);
  assert.deepEqual(detailOnly.descriptors[0].clause, clause({ project: 'atlas', branch: 'task/apex-18' }));
  const call = A.selectionDescriptors(t, new Set([A.contextKey(t.groups[2], t.groups[2].nodes[0])]));
  assert.equal(call.generic, true);
  assert.equal(A.selectionDescriptors(t, new Set()).descriptors.length, 0);
  // identical clauses collapse
  const dup = { groups: [{ app: 'a', nodes: [{ id: '1', label: 'x', seconds: 10, clause: { app: 'a' } }, { id: '2', label: 'y', seconds: 10, clause: { app: 'a' } }] }] };
  assert.equal(A.selectionDescriptors(dup, new Set(['a|1', 'a|2'])).descriptors.length, 1);
});

test('splitSuggestions: best candidate per suggestion, >= 0.8 acceptable, blocks apart, junk dropped', () => {
  const s = A.splitSuggestions(sugg());
  assert.deepEqual(s.acceptable.map((x) => [x.s.label, x.cand.wp_id, x.cand.score]), [['VS Code · atlas', 1234, 0.9], ['Terminal · atlas', 1234, 0.85]]);
  assert.deepEqual(s.others.map((x) => x.s.label), ['Chrome · github.com']);
  assert.deepEqual(s.blocks, [{ start: 1764745000, end: 1764748600, title: 'Dentist <i>x</i>' }]);
  assert.equal(A.splitSuggestions(null).acceptable.length, 0);
  assert.equal(A.splitSuggestions(sugg(), 0.5).others.length, 0, 'a lower threshold moves suggestions into acceptable');
  assert.equal(A.bestCandidate({ candidates: [] }), null);
});

test('groupByWp makes one group per work package with unique clauses; acceptBody is a persistent rule from Monday', () => {
  const s = A.splitSuggestions(sugg());
  const groups = A.groupByWp(s.acceptable);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].wp_id, 1234);
  assert.equal(groups[0].clauses.length, 2);
  assert.equal(groups[0].seconds, 7200);
  assert.deepEqual(groups[0].labels, ['VS Code · atlas', 'Terminal · atlas']);
  const body = A.acceptBody(groups[0], { from: '2026-11-30', to: '2026-12-03' });
  assert.deepEqual(body, {
    clauses: groups[0].clauses, action: 'assign', wp: { id: 1234 }, persist: true, applies_from: '2026-11-30', activity_id: null, comment: null, scope: { from: '2026-11-30', to: '2026-12-03' },
  });
  assert.equal(A.acceptBody(groups[0], { from: '2026-12-02', to: '2026-12-02' }).applies_from, '2026-11-30', 'Monday of the viewed week, not the day itself');
  assert.equal(A.wpText({ wp_key: 'K-1', subject: 'S' }), 'K-1 S');
  assert.equal(A.wpText({ wp_id: 7 }), '#7');
});

test('presetRanges end today; rangeLabel is compact', () => {
  const p = A.presetRanges('2026-12-03');
  assert.deepEqual(p.map((x) => [x.id, x.from, x.to]), [['today', '2026-12-03', '2026-12-03'], ['week', '2026-11-30', '2026-12-03'], ['lastweek', '2026-11-23', '2026-11-29'], ['7', '2026-11-27', '2026-12-03'], ['30', '2026-11-04', '2026-12-03']]);
  assert.equal(p.find((x) => x.id === 'lastweek').label, 'Last week');
  assert.equal(A.rangeLabel({ from: '2026-12-03', to: '2026-12-03' }), 'Thu 3 Dec 2026');
  assert.equal(A.rangeLabel({ from: '2026-11-30', to: '2026-12-03' }), 'Mon 30 Nov – Thu 3 Dec 2026');
});

test('presetRanges: "Last week" is last Monday to last Sunday whatever day today is', () => {
  const last = (today) => { const x = A.presetRanges(today).find((q) => q.id === 'lastweek'); return [x.from, x.to]; };
  assert.deepEqual(last('2026-12-04'), ['2026-11-23', '2026-11-29'], 'a Friday');
  assert.deepEqual(last('2026-11-30'), ['2026-11-23', '2026-11-29'], 'a Monday: the week that just ended');
  assert.deepEqual(last('2026-12-06'), ['2026-11-23', '2026-11-29'], 'a Sunday belongs to the week that started on Monday');
  assert.deepEqual(last('2027-01-01'), ['2026-12-21', '2026-12-27'], 'across a year end');
});

test('startPlan: the rule starts at the Monday of the earliest claimed day INSIDE the viewed range, and the impact is what the API will report', () => {
  const range = { from: '2026-11-04', to: '2026-12-03' };
  const preview = { seconds: 9999, days: { '2026-11-02': 600, '2026-11-25': 3600, '2026-11-26': 1800, '2026-12-02': 900, '2026-12-04': 60, junk: 5, '2026-11-20': 0 }, unpushed_days: 6 };
  const plan = A.startPlan(preview, range);
  assert.equal(plan.kind, 'earliest');
  assert.equal(plan.appliesFrom, '2026-11-23', 'Wednesday 25 Nov -> Monday 23 Nov; 2 Nov is before the range, the zero day and the junk key are ignored');
  assert.equal(plan.seconds, 3600 + 1800 + 900 + 60, 'the days from the start of the rule up to today, like POST /api/assign');
});

test('startPlan: nothing claimed in the range keeps the narrow default (Monday of the end); an unknown impact covers the whole viewed range', () => {
  const range = { from: '2026-11-04', to: '2026-12-03' };
  const none = A.startPlan({ seconds: 0, days: {}, unpushed_days: 0 }, range);
  assert.deepEqual([none.kind, none.appliesFrom, none.seconds], ['none', '2026-11-30', 0]);
  assert.deepEqual(A.startPlan(null, range).kind, 'none');
  const unknown = A.unknownPlan(range);
  assert.deepEqual([unknown.kind, unknown.appliesFrom, unknown.seconds], ['unknown', '2026-11-02', null], 'Monday of the START: the suggestion total covers the whole range');
});

// ------------------------------------------------------------------------------------------ render

function setup({ extra = {}, keepFilters = false, range = null } = {}) {
  resetBody();
  UI.state.range = range || { from: '2026-11-30', to: '2026-12-02' };
  if (!keepFilters) {
    A._filters.unassignedOnly = false;
    A._filters.search = '';
    A._filters.minMinutes = A.DEFAULT_MIN_MINUTES;
  }
  const posts = [];
  const calls = installFetch({
    'GET /api/activities': () => tree(),
    'GET /api/suggestions': () => sugg(),
    'POST /api/assign': (q, body) => { posts.push(['assign', body]); return { created_rule_ids: [posts.length * 10], created_manual_ids: [], replaced_rule_ids: [], affected_s: 1000, warnings: body.wp.id === 5001 ? ['out_of_scope'] : [] }; },
    'POST /api/assign/undo': (q, body) => { posts.push(['undo', body]); return { ok: true }; },
    ...extra,
  });
  const cap = { assign: [], block: [], toasts: [], navs: [], confirms: [], announce: 0 };
  Object.assign(A.deps, {
    openAssignDialog: async (a) => { cap.assign.push(a); return { changed: true }; },
    openBlockDialog: async (a) => { cap.block.push(a); return { changed: true }; },
    confirmDialog: async (a) => { cap.confirms.push(a); return true; },
    toast: (m, o) => { cap.toasts.push([m, o]); return { dismiss() {} }; },
    navigate: (h) => cap.navs.push(h),
    announceChange: () => { cap.announce += 1; },
  });
  return { calls, posts, cap };
}

async function mount(opts) {
  const ctx = setup(opts);
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await A.default.render(container, {});
  return { ...ctx, container, view: A.default };
}

const byClass = (root, cls) => findAll(root, (n) => (n.attrs.get('class') || '').split(/\s+/).includes(cls));
const buttons = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.includes(label));
const settle = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const boxFor = (container, label) => findAll(container, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === `Select ${label}`)[0];
const tick = (box, on = true) => { box.checked = on; box.dispatchEvent(new globalThis.Event('change')); };

test('render: groups, rows, badges, bars and the suggestion list appear; the default min duration hides the 1 min context', async () => {
  const { container, view, calls } = await mount();
  try {
    assert.equal(container.querySelector('h1').textContent, 'Assign');
    assert.deepEqual(calls.find((c) => c.path === '/api/activities').query, { from: '2026-11-30', to: '2026-12-02' });
    const text = container.textContent;
    assert.ok(text.includes('atlas') && text.includes('youtube.com'));
    assert.ok(!text.includes('scratch'), 'the 1 minute context is under the 2 minute default');
    assert.match(text, /1 hidden because they are shorter than 2 min/);
    assert.ok(text.includes('Mixed'));
    assert.ok(text.includes('Ignored'));
    assert.ok(text.includes('Unassigned'));
    assert.ok(text.includes('check'), 'the weak meeting flag');
    assert.ok(text.includes('generic "Call"'));
    assert.equal(byClass(container, 'as-bar').length > 0, true);
    // suggestions first, with the bulk accept button
    const sec = container.querySelector('section[aria-label="Suggestions"]');
    assert.equal(sec.hidden, false);
    assert.ok(buttons(sec, 'Accept 2 suggestions ≥ 0.8').length === 1);
    assert.ok(sec.textContent.includes('K-1234 Subject 1234'));
    assert.ok(sec.textContent.includes('score 0.90'));
    assert.ok(sec.textContent.includes('branch matches · commit at 11:42'), 'two reasons at most');
    assert.ok(!sec.textContent.includes('third'));
    assert.ok(sec.textContent.includes('1 weaker suggestion'));
    assert.ok(sec.textContent.includes('Dentist <i>x</i>'));
    assert.equal(findAll(container, (n) => n.tagName === 'I').length, 0);
  } finally {
    view.destroy();
  }
});

test('render: the tree is plain nested lists with labelled checkboxes and expand buttons (no ARIA tree needed)', async () => {
  const { container, view } = await mount();
  try {
    const twists = byClass(container, 'as-twist').filter((b) => b.getAttribute('aria-expanded') !== null);
    assert.ok(twists.length >= 4);
    const atlasTwist = findAll(container, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Expand atlas')[0];
    assert.equal(atlasTwist.getAttribute('aria-expanded'), 'false');
    atlasTwist.click();
    assert.ok(container.textContent.includes('branch task/apex-17'));
    assert.ok(!container.textContent.includes('branch tiny'), 'a 30 s detail is under the minimum');
    const collapse = findAll(container, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Collapse atlas')[0];
    assert.equal(collapse.getAttribute('aria-expanded'), 'true');
  } finally {
    view.destroy();
  }
});

test('render: ticking rows shows the action bar; Assign sends the exact clauses; a generic Call turns persistence off', async () => {
  const { container, view, cap, calls } = await mount();
  try {
    const bar = container.querySelector('.sticky-bar');
    assert.equal(bar.hidden, true);
    tick(boxFor(container, 'atlas'));
    tick(boxFor(container, 'harbor'));
    assert.equal(bar.hidden, false);
    assert.match(bar.textContent, /2 selected · 2h 30m \(1h 40m unassigned\)/);
    buttons(bar, 'Assign to work package')[0].click();
    await settle();
    const args = cap.assign.at(-1);
    assert.deepEqual(args.clauses.map((c) => c.label), ['atlas', 'harbor']);
    assert.equal(args.ranges, null);
    assert.deepEqual(args.scope, { from: '2026-11-30', to: '2026-12-02' });
    assert.equal(args.defaults.persist, true);
    assert.equal(args.seconds, 9000);
    // the dialog changed something: selection cleared, data reloaded
    assert.equal(container.querySelector('.sticky-bar').hidden, true);
    assert.ok(calls.filter((c) => c.path === '/api/activities').length >= 2);
    // generic call
    tick(boxFor(container, 'Meeting · Call'));
    assert.match(container.querySelector('.sticky-bar').textContent, /generic "Call"/);
    await view.assignSelection();
    assert.equal(cap.assign.at(-1).defaults.persist, false);
  } finally {
    view.destroy();
  }
});

test('render: "Ignore selected as not work" opens the dialog in ignore mode', async () => {
  const { container, view, cap } = await mount();
  try {
    tick(boxFor(container, 'youtube.com'));
    buttons(container.querySelector('.sticky-bar'), 'Ignore selected as not work')[0].click();
    await settle();
    assert.equal(cap.assign.at(-1).defaults.action, 'ignore');
    assert.deepEqual(cap.assign.at(-1).clauses.map((c) => c.label), ['youtube.com']);
  } finally {
    view.destroy();
  }
});

test('render: Select visible selects context rows only, the group box is tri-state, Clear empties it', async () => {
  const { container, view } = await mount();
  try {
    buttons(container, 'Select visible')[0].click();
    assert.equal(container.querySelector('.sticky-bar').hidden, false);
    assert.match(container.querySelector('.sticky-bar').textContent, /5 selected/);
    const groupBox = findAll(container, (n) => n.tagName === 'INPUT' && /Select all shown in VS Code/.test(n.getAttribute('aria-label') || ''))[0];
    assert.equal(groupBox.checked, true);
    tick(boxFor(container, 'harbor'), false);
    assert.equal(groupBox.checked, false);
    assert.equal(groupBox.indeterminate, true);
    tick(groupBox, true);
    assert.equal(boxFor(container, 'harbor').checked, true);
    buttons(container, 'Clear selection')[0].click();
    assert.equal(container.querySelector('.sticky-bar').hidden, true);
  } finally {
    view.destroy();
  }
});

test('render: filters (unassigned only, search, min duration) rebuild the tree and persist across renders', async () => {
  const { container, view } = await mount();
  try {
    const un = container.querySelector('#as-unassigned');
    un.checked = true;
    un.dispatchEvent(new globalThis.Event('change'));
    assert.ok(!container.textContent.includes('youtube.com'));
    assert.equal(A._filters.unassignedOnly, true);
    const slider = container.querySelector('#as-min');
    slider.value = '0';
    slider.dispatchEvent(new globalThis.Event('input'));
    assert.ok(container.textContent.includes('scratch'), 'min duration 0 shows the 1 minute context');
    assert.match(container.querySelector('output').textContent, /show all/);
    const search = container.querySelector('input[type="search"]');
    search.value = 'harbor';
    search.dispatchEvent(new globalThis.Event('input'));
    await settle(200);
    assert.ok(container.textContent.includes('harbor') && !container.textContent.includes('scratch'));
    assert.equal(A._filters.search, 'harbor');
    view.destroy();
    // the filters survive a re-render (e.g. changing the date range)
    const again = await mount({ keepFilters: true });
    assert.equal(again.container.querySelector('#as-unassigned').checked, true);
    assert.equal(again.container.querySelector('input[type="search"]').value, 'harbor');
    again.view.destroy();
  } finally {
    view.destroy();
  }
});

test('render: empty and no-match states say what to do', async () => {
  const empty = await mount({ extra: { 'GET /api/activities': () => ({ groups: [] }) } });
  assert.ok(empty.container.textContent.includes('No activity in this range'));
  empty.view.destroy();
  const { container, view } = await mount();
  try {
    const search = container.querySelector('input[type="search"]');
    search.value = 'zzzz';
    search.dispatchEvent(new globalThis.Event('input'));
    await settle(200);
    assert.ok(container.textContent.includes('Nothing matches the filters'));
  } finally {
    view.destroy();
  }
});

test('render: accept one suggestion posts a persistent rule from Monday and offers Undo', async () => {
  const { container, view, posts, cap } = await mount();
  try {
    buttons(container.querySelector('section[aria-label="Suggestions"]'), 'Accept').find((b) => b.textContent === 'Accept').click();
    await settle();
    assert.equal(posts.length, 1);
    assert.deepEqual(posts[0][1], {
      clauses: [clause({ project: 'atlas' })], action: 'assign', wp: { id: 1234 }, persist: true, applies_from: '2026-11-30', activity_id: null, comment: null, scope: { from: '2026-11-30', to: '2026-12-02' },
    });
    const t = cap.toasts.find(([m, o]) => o && o.actionLabel === 'Undo');
    assert.ok(t, 'an Undo toast');
    await t[1].onAction();
    assert.deepEqual(posts.at(-1), ['undo', { created_rule_ids: [10], created_manual_ids: [], replaced: [] }]);
  } finally {
    view.destroy();
  }
});

test('render: bulk accept asks first, groups by work package, applies in one go and undoes everything at once', async () => {
  const { container, view, posts, cap } = await mount();
  try {
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(40);
    assert.equal(cap.confirms.length, 1);
    assert.match(cap.confirms[0].title, /Accept 2 suggestions\?/);
    assert.equal(posts.filter((p) => p[0] === 'assign').length, 1, 'both suggestions target the same work package: one request');
    assert.equal(posts[0][1].clauses.length, 2);
    const t = cap.toasts.find(([m, o]) => o && o.actionLabel === 'Undo');
    await t[1].onAction();
    assert.equal(posts.filter((p) => p[0] === 'undo').length, 1);
    assert.match(cap.toasts.at(-1)[0], /Undone/);
  } finally {
    view.destroy();
  }
});

test('render: declining the bulk confirmation changes nothing', async () => {
  const { container, view, posts, cap } = await mount();
  try {
    A.deps.confirmDialog = async () => false;
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(40);
    assert.equal(posts.length, 0);
    assert.equal(cap.toasts.length, 0);
  } finally {
    view.destroy();
  }
});

test('render: a failure halfway through bulk accept reports it and offers to undo what was applied', async () => {
  let n = 0;
  const { container, view, cap, posts } = await mount({
    extra: {
      'POST /api/assign': (q, body) => {
        n += 1;
        if (n === 2) return { __status: 422, json: { error: { code: 'bad', message: 'nope' } } };
        return { created_rule_ids: [n], created_manual_ids: [], affected_s: 10 };
      },
    },
  });
  try {
    // make the two suggestions target two different work packages so there are two requests
    const sess = view._session();
    sess.sugg.acceptable[1].cand = { ...sess.sugg.acceptable[1].cand, wp_id: 1301 };
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    const err = cap.toasts.find(([m]) => /Stopped after 1 of 2: nope/.test(m));
    assert.ok(err);
    assert.equal(err[1].actionLabel, 'Undo those');
    await err[1].onAction();
    assert.deepEqual(posts, [['undo', { created_rule_ids: [1], created_manual_ids: [], replaced: [] }]], 'only the request that succeeded is undone');
  } finally {
    view.destroy();
  }
});

test('render: out-of-scope work packages are explained after accepting', async () => {
  const { container, view, cap } = await mount({ extra: { 'GET /api/suggestions': () => ({ suggestions: [{ ctx_key: 'a', label: 'X', clause: { app: 'x', p: 'q' }, seconds: 600, candidates: [cand(5001, 0.95)] }] }) } });
  try {
    buttons(container, 'Accept').find((b) => b.textContent === 'Accept').click();
    await settle();
    assert.ok(cap.toasts.some(([m]) => /outside the allowed scope/.test(m)));
  } finally {
    view.destroy();
  }
});

test('render: Choose… opens the dialog with the candidate pre-selected; calendar blocks open the block dialog', async () => {
  const { container, view, cap } = await mount();
  try {
    buttons(container, 'Choose…')[0].click();
    await settle();
    const a = cap.assign.at(-1);
    assert.equal(a.defaults.wp.wp_id, 1234);
    assert.deepEqual(a.clauses[0].clause, clause({ project: 'atlas' }));
    buttons(container, 'Add as block…')[0].click();
    await settle();
    assert.deepEqual(cap.block.at(-1), { start: 1764745000, end: 1764748600 });
  } finally {
    view.destroy();
  }
});

test('render: range presets navigate through the router with from/to; the date inputs apply in place (DEF-3, see assign-range-input.test.mjs)', async () => {
  const { container, view, cap, calls } = await mount();
  try {
    buttons(container, 'Last 7 days')[0].click();
    assert.match(cap.navs.at(-1), /^#\/assign\?from=\d{4}-\d{2}-\d{2}&to=\d{4}-\d{2}-\d{2}$/);
    const byLabel = (l) => findAll(container, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === l)[0];
    const to = byLabel('To date');
    const from = byLabel('From date');
    const loads = () => calls.filter((c) => c.path === '/api/activities').length;
    const before = loads();
    from.value = '2026-12-02';
    to.value = '2026-11-28';
    to.dispatchEvent(new globalThis.Event('keydown', { key: 'Enter', bubbles: false }));
    assert.equal(loads(), before + 1, 'a reversed range is put in order and loaded');
    assert.deepEqual(calls.filter((c) => c.path === '/api/activities').at(-1).query, { from: '2026-11-28', to: '2026-12-02' });
    assert.deepEqual([from.value, to.value], ['2026-11-28', '2026-12-02']);
    from.value = '';
    from.dispatchEvent(new globalThis.Event('keydown', { key: 'Enter', bubbles: false }));
    assert.equal(loads(), before + 1, 'an empty date is ignored');
    assert.equal(cap.navs.length, 1, 'only the preset navigated');
  } finally {
    view.destroy();
  }
});

test('render: suggestions failing does not break the tree; a failing tree shows a retry panel', async () => {
  const noSugg = await mount({ extra: { 'GET /api/suggestions': () => ({ __status: 500, json: { error: { code: 'x', message: 'down' } } }) } });
  assert.ok(noSugg.container.textContent.includes('youtube.com'));
  assert.equal(noSugg.container.querySelector('section[aria-label="Suggestions"]').hidden, true);
  noSugg.view.destroy();
  const broken = await mount({ extra: { 'GET /api/activities': () => ({ __status: 502, json: { error: { code: 'x', message: 'daemon says no' } } }) } });
  assert.ok(broken.container.textContent.includes('daemon says no'));
  assert.equal(broken.container.querySelector('.as-root').hidden, true);
  broken.view.destroy();
});

test('render: a change announced elsewhere reloads and forgets ticks of rows that vanished', async () => {
  const { container, view, calls } = await mount();
  try {
    tick(boxFor(container, 'harbor'));
    assert.equal(container.querySelector('.sticky-bar').hidden, false);
    const sess = view._session();
    sess.selected.add('vscode|gone');
    globalThis.document.dispatchEvent(new globalThis.Event('kiply:changed'));
    await settle(220);
    assert.ok(calls.filter((c) => c.path === '/api/activities').length >= 2);
    assert.equal(sess.selected.has('vscode|gone'), false);
    assert.equal(sess.selected.has('vscode|vscode|project=harbor'), true);
  } finally {
    view.destroy();
  }
});

test('the view follows the shell contract and cleans up its listeners', async () => {
  const v = A.default;
  assert.equal(v.id, 'assign');
  assert.equal(v.title, 'Assign');
  for (const m of ['render', 'destroy', 'assignSelection']) assert.equal(typeof v[m], 'function');
  const before = globalThis.document.listenerCount('kiply:changed');
  const { view } = await mount();
  assert.equal(globalThis.document.listenerCount('kiply:changed'), before + 1);
  view.destroy();
  assert.equal(globalThis.document.listenerCount('kiply:changed'), before);
  const r = await v.assignSelection();
  assert.equal(r.changed, false, 'the "a" key with no view rendered is harmless');
});


// ------------------------------------------------------------------------------------------ G1: where a suggested rule starts

// A Monday-morning catch-up: the range is the last 30 days, the suggested time is last week, and "Accept" used to start the rule
// on the Monday of the END of the range (this week), so POST /api/assign touched 0 s while the suggestion promised the whole total.
function longRange() {
  const today = UI.todayStr();
  const first = UI.addDays(today, -10);
  const second = UI.addDays(today, -3);
  return { today, first, second, range: { from: UI.addDays(today, -29), to: today } };
}

test('render: accepting one suggestion over a long range starts the rule at the Monday of its earliest time', async () => {
  const { today, first, second, range } = longRange();
  const previews = [];
  const { container, view, posts } = await mount({
    range,
    extra: { 'POST /api/rules/preview': (q, body) => { previews.push(body); return { seconds: 5400, days: { [first]: 3600, [second]: 1800 }, unpushed_days: 2 }; } },
  });
  try {
    buttons(container.querySelector('section[aria-label="Suggestions"]'), 'Accept').find((b) => b.textContent === 'Accept').click();
    await settle(40);
    assert.equal(previews.length, 1, 'one preview, for the one rule');
    assert.deepEqual(previews[0], { clauses: [clause({ project: 'atlas' })], action: 'assign', wp: { id: 1234 }, applies_from: null, from: UI.mondayOf(range.from), to: today });
    assert.equal(posts.length, 1);
    assert.equal(posts[0][1].applies_from, UI.mondayOf(first), 'the Monday of the first week with this time, not the Monday of today');
    assert.notEqual(posts[0][1].applies_from, UI.mondayOf(today));
    assert.deepEqual(posts[0][1].scope, range);
  } finally {
    view.destroy();
  }
});

test('render: the bulk confirmation shows where each rule starts and how much it assigns, and applies exactly that', async () => {
  const { first, second, range } = longRange();
  const start = UI.mondayOf(first);
  const { container, view, posts, cap } = await mount({
    range,
    extra: {
      'POST /api/rules/preview': (q, body) => (body.wp.id === 1234
        ? { seconds: 5400, days: { [first]: 3600, [second]: 1800 }, unpushed_days: 2 }
        : { seconds: 600, days: { [second]: 600 }, unpushed_days: 1 }),
    },
  });
  try {
    // two work packages: two rules, two previews
    const sess = view._session();
    sess.sugg.acceptable[1].cand = { ...sess.sugg.acceptable[1].cand, wp_id: 1301 };
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    assert.equal(cap.confirms.length, 1);
    const text = cap.confirms[0].body.textContent;
    assert.ok(text.includes(UI.fmtDay(start)), `the start day of the first rule is listed: ${text}`);
    assert.ok(text.includes(UI.fmtDay(UI.mondayOf(second))), 'and the start day of the second one');
    assert.ok(text.includes('assigns 1h 30m now'), 'impact of the first rule');
    assert.ok(text.includes('assigns 10m now'), 'impact of the second rule');
    assert.ok(text.includes('1h 40m'), `the total, ${text}`);
    assert.ok(!/Monday of this week/.test(text), 'no longer claims "this week"');
    const assigns = posts.filter((p) => p[0] === 'assign');
    assert.deepEqual(assigns.map((p) => p[1].applies_from), [start, UI.mondayOf(second)]);
    const done = cap.toasts.find(([m]) => /assigned by/.test(m));
    assert.ok(done[0].includes(UI.fmtDay(start)), done[0]);
    assert.ok(!/Monday of this week/.test(done[0]), done[0]);
  } finally {
    view.destroy();
  }
});

test('render: the numbers in the bulk confirmation are the ones the API reports when it applies the rules', async () => {
  // range.from is a Thursday three weeks back; the Monday before it is in the preview window but not in the viewed range
  const M = UI.mondayOf(UI.todayStr());
  const range = { from: UI.addDays(M, -18), to: UI.todayStr() };
  const before = UI.addDays(M, -21);
  const first = UI.addDays(M, -17); // the first claimed day of the range: a Friday, in the same week as `before`
  const claimed = { [before]: 7000, [first]: 3600, [UI.addDays(M, -3)]: 1800 };
  const impactOf = (appliesFrom) => Object.entries(claimed).filter(([d]) => !appliesFrom || d >= appliesFrom).reduce((a, [, v]) => a + v, 0);
  const { container, view, cap } = await mount({
    range,
    extra: {
      'POST /api/rules/preview': (q, body) => ({ seconds: impactOf(body.applies_from), days: Object.fromEntries(Object.entries(claimed).filter(([d]) => d >= body.from && (!body.applies_from || d >= body.applies_from))), unpushed_days: 3 }),
      'POST /api/assign': (q, body) => ({ created_rule_ids: [1], created_manual_ids: [], replaced_rule_ids: [], affected_s: impactOf(body.applies_from), warnings: [] }),
    },
  });
  try {
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    const shown = cap.confirms[0].body.textContent;
    const reported = cap.toasts.find(([m]) => /assigned by/.test(m))[0];
    // the rule starts on the Monday of the week of `first`, which is `before`: the API counts that earlier claim too
    assert.equal(UI.mondayOf(first), before);
    const expected = UI.fmtDuration(impactOf(before));
    assert.equal(expected, '3h 27m');
    assert.ok(shown.includes(`assigns ${expected} now`), `${expected} in ${shown}`);
    assert.ok(shown.includes(`Together they assign ${expected}`), shown);
    assert.ok(reported.startsWith(`${expected} assigned`), `${expected} in ${reported}`);
  } finally {
    view.destroy();
  }
});

test('render: when the impact cannot be computed the rule covers the whole viewed range and the dialog says so', async () => {
  const { range } = longRange();
  // no route for /api/rules/preview: the fake answers 404 like an older daemon
  const { container, view, posts, cap } = await mount({ range });
  try {
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    assert.match(cap.confirms[0].body.textContent, /impact unavailable/i);
    assert.equal(posts.filter((p) => p[0] === 'assign')[0][1].applies_from, UI.mondayOf(range.from), 'Monday of the START of the range: nothing the suggestion counted is left out');
    assert.ok(cap.confirms[0].body.textContent.includes(UI.fmtDay(UI.mondayOf(range.from))));
  } finally {
    view.destroy();
  }
});

test('render: a rule that claims no time in the viewed range keeps the narrow start (Monday of the end) and says it assigns nothing yet', async () => {
  const { range } = longRange();
  const { container, view, posts, cap } = await mount({ range, extra: { 'POST /api/rules/preview': () => ({ seconds: 0, days: {}, unpushed_days: 0 }) } });
  try {
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    assert.match(cap.confirms[0].body.textContent, /no recorded time to assign yet/);
    assert.equal(posts.filter((p) => p[0] === 'assign')[0][1].applies_from, UI.mondayOf(range.to));
  } finally {
    view.destroy();
  }
});

test('render: declining the bulk confirmation after the impact preview writes nothing', async () => {
  const { first, range } = longRange();
  const { container, view, posts, cap } = await mount({ range, extra: { 'POST /api/rules/preview': () => ({ seconds: 60, days: { [first]: 60 }, unpushed_days: 1 }) } });
  try {
    A.deps.confirmDialog = async () => false;
    buttons(container, 'Accept 2 suggestions ≥ 0.8')[0].click();
    await settle(60);
    assert.equal(posts.length, 0, 'the preview is a read; nothing was assigned');
    assert.equal(cap.toasts.length, 0);
  } finally {
    view.destroy();
  }
});

test('render: "Last week" is offered among the range presets and navigates to last Monday..Sunday', async () => {
  const { container, view, cap } = await mount();
  try {
    const labels = findAll(container.querySelector('.seg'), (n) => n.tagName === 'BUTTON').map((b) => b.textContent);
    assert.deepEqual(labels, ['Today', 'This week', 'Last week', 'Last 7 days', 'Last 30 days']);
    buttons(container, 'Last week')[0].click();
    const lastMonday = UI.mondayOf(UI.addDays(UI.todayStr(), -7));
    assert.equal(cap.navs.at(-1), `#/assign?from=${lastMonday}&to=${UI.addDays(lastMonday, 6)}`);
  } finally {
    view.destroy();
  }
});
