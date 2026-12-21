// "Activities in this range" (kiply/web/range_activities.js): the Assign view's tree, with its checkboxes and twist buttons, for the time
// selected on the Day timeline. Run: node --test tests/js/view-range-activities.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const R = await import('../../kiply/web/range_activities.js');

const node = (label, seconds, extra = {}) => ({ id: label, level: 'context', label, seconds, assigned_s: 0, unassigned_s: seconds, ignored_s: 0, clause: { app: 'x', name: label }, assignment: null, children: [], ...extra });
const TREE = () => ({
  groups: [
    { app: 'chrome', label: 'Chrome', seconds: 1800, nodes: [node('github.com', 1500, { children: [node('AcmeLabs/web-portal', 900, { level: 'detail' }), node('/', 300, { level: 'detail' }), node('Everything else', 300, { level: 'detail', residual: true })] }), node('example.com', 300)] },
    { app: 'vscode', label: 'VS Code', seconds: 600, nodes: [node('atlas', 600, { assigned_s: 600, unassigned_s: 0, assignment: { action: 'assign', wp_key: 'APEX-17', wp_id: 1234, mixed: false } })] },
  ],
});

const tick = (box, on = true) => { box.checked = on; box.dispatchEvent(new globalThis.Event('change')); };
const boxes = (root) => findAll(root, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'checkbox');
const twists = (root) => findAll(root, (n) => n.tagName === 'BUTTON' && (n.attrs.get('class') || '').includes('as-twist'));
const box = (root, label) => boxes(root).find((b) => b.getAttribute('aria-label') === label);
const button = (root, label) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === label)[0];

test('treeLines counts the rows a fully open tree would show, and hasActivities tolerates odd answers', () => {
  assert.equal(R.treeLines(TREE()), 2 + 3 + 1);
  assert.equal(R.treeLines(null), 0);
  assert.equal(R.treeLines({ groups: [null, { nodes: [null, { children: null }] }] }), 2);
  assert.equal(R.hasActivities(TREE()), true);
  for (const odd of [null, {}, { groups: [] }, { groups: [null, { app: 'x' }, { nodes: [null, { id: 'n' }] }] }]) assert.equal(R.hasActivities(odd), false);
});

test('the panel shows the tree like the Assign view: apps, contexts and pages with twist buttons, checkboxes and badges', () => {
  const panel = R.createRangePanel();
  panel.setTree(TREE(), { open: true });
  const t = panel.node.textContent;
  for (const part of ['Activities in this range', 'Chrome', 'github.com', 'AcmeLabs/web-portal', 'Everything else', 'example.com', 'VS Code', 'atlas', '→ APEX-17', 'Unassigned', '25m']) assert.ok(t.includes(part), `${part} in ${t}`);
  assert.equal(panel.node.getAttribute('aria-label'), 'Activities in this range');
  // a visible chevron button per app and per context that has pages, never a bare <details> marker
  const tw = twists(panel.node);
  assert.deepEqual(tw.map((b) => b.getAttribute('aria-label')), ['Collapse Chrome', 'Collapse github.com', 'Collapse VS Code']);
  assert.ok(tw.every((b) => b.querySelector('svg')), 'each twist draws its chevron');
  assert.equal(findAll(panel.node, (n) => n.tagName === 'DETAILS').length, 0);
  // one checkbox per app, context and page, and the "Unassigned only" filter
  assert.equal(boxes(panel.node).length, 2 + 3 + 3 + 1);
  const residual = findAll(panel.node, (n) => n.tagName === 'LABEL' && n.textContent === 'Everything else')[0];
  assert.match(residual.getAttribute('title'), /no row above names/);
});

test('a row shows the most used page title after its address, the others and their times in the tooltip', () => {
  const tree = { groups: [{ app: 'chrome', label: 'Chrome', seconds: 600, nodes: [node('acme.sharepoint.example', 600, { children: [
    node(':p:/r', 500, { level: 'detail', titles: [{ title: 'Budget 2027.pptx', seconds: 400 }, { title: 'Offsite plan.pptx', seconds: 100 }] }),
    node('/', 100, { level: 'detail' }),
  ] })] }] };
  const panel = R.createRangePanel();
  panel.setTree(tree, { open: true });
  const shown = findAll(panel.node, (n) => (n.attrs.get('class') || '').includes('as-titles'));
  assert.equal(shown.length, 1, 'only the row that has titles shows them');
  assert.equal(shown[0].textContent, ' · Budget 2027.pptx +1');
  assert.match(shown[0].getAttribute('title'), /Budget 2027\.pptx \(7m\)\nOffsite plan\.pptx \(2m\)/);
  assert.ok(panel.node.textContent.includes(':p:/r'), 'the address is still there');
});

test('a short tree opens its contexts, a long one only its apps, and the twist buttons open and close rows', () => {
  const panel = R.createRangePanel();
  panel.setTree(TREE(), { open: true });
  assert.ok(panel.node.textContent.includes('AcmeLabs/web-portal'));
  const many = { groups: [{ app: 'chrome', label: 'Chrome', seconds: 4000, nodes: Array.from({ length: 40 }, (_, i) => node(`site-${i}.com`, 100, { children: [node('/', 100, { level: 'detail' })] })) }] };
  const long = R.createRangePanel();
  long.setTree(many, { open: true });
  assert.equal(findAll(long.node, (n) => n.tagName === 'LI').length, 40, 'forty contexts and no page rows');
  const first = twists(long.node).find((b) => b.getAttribute('aria-label') === 'Expand site-0.com');
  assert.equal(first.getAttribute('aria-expanded'), 'false');
  first.click();
  assert.equal(twists(long.node).find((b) => b.getAttribute('aria-label') === 'Collapse site-0.com').getAttribute('aria-expanded'), 'true');
  button(long.node, 'Expand all').click();
  assert.equal(findAll(long.node, (n) => n.tagName === 'LI').length, 80);
  button(long.node, 'Collapse all').click();
  assert.equal(findAll(long.node, (n) => n.tagName === 'LI').length, 40);
});

test('ticking a row reports the change; the selection holds the clause of what is ticked, a page replacing its context', () => {
  let changes = 0;
  const panel = R.createRangePanel({ onChange: () => { changes += 1; } });
  panel.setTree(TREE(), { open: true });
  changes = 0;
  tick(box(panel.node, 'Select AcmeLabs/web-portal'));
  tick(box(panel.node, 'Select atlas'));
  assert.ok(changes >= 2);
  const sel = panel.tree.selection();
  assert.deepEqual(sel.descriptors.map((d) => [d.label, d.seconds]), [['AcmeLabs/web-portal', 900], ['atlas', 600]]);
  assert.equal(sel.seconds, 1500);
  assert.equal(sel.unassigned, 900, 'the assigned VS Code time is not counted as unassigned');
  // the context covers its pages: ticking it drops them from the selection
  tick(box(panel.node, 'Select github.com'));
  assert.deepEqual(panel.tree.selection().descriptors.map((d) => d.label), ['github.com', 'atlas']);
  // an app box ticks all its contexts and shows a partial state
  tick(box(panel.node, 'Select all shown in Chrome'));
  assert.deepEqual(panel.tree.selection().descriptors.map((d) => d.label).sort(), ['atlas', 'example.com', 'github.com']);
  tick(box(panel.node, 'Select example.com'), false);
  assert.equal(box(panel.node, 'Select all shown in Chrome').indeterminate, true);
});

test('Select visible ticks every context; Unassigned only hides what is assigned', () => {
  const panel = R.createRangePanel();
  panel.setTree(TREE(), { open: true });
  button(panel.node, 'Select visible').click();
  assert.deepEqual(panel.tree.selection().descriptors.map((d) => d.label).sort(), ['atlas', 'example.com', 'github.com']);
  tick(findAll(panel.node, (n) => n.tagName === 'INPUT' && n.getAttribute('id') === 'ra-unassigned')[0]);
  assert.equal(box(panel.node, 'Select atlas'), undefined, 'the assigned context is hidden');
  assert.ok(box(panel.node, 'Select github.com'));
});

test('ticks survive a new answer for the same range, and rows that vanished are forgotten', () => {
  const panel = R.createRangePanel();
  panel.setTree(TREE(), { open: true });
  tick(box(panel.node, 'Select example.com'));
  tick(box(panel.node, 'Select atlas'));
  const next = TREE();
  next.groups[1].nodes = []; // atlas got assigned away elsewhere and left the range
  panel.setTree(next);
  assert.deepEqual(panel.tree.selection().descriptors.map((d) => d.label), ['example.com']);
  assert.equal(box(panel.node, 'Select example.com').checked, true);
});

test('reset forgets the tree, the ticks and the filter', () => {
  const panel = R.createRangePanel();
  panel.setTree(TREE(), { open: true });
  tick(box(panel.node, 'Select example.com'));
  assert.equal(panel.hasRows, true);
  panel.reset();
  assert.equal(panel.hasRows, false);
  assert.equal(panel.tree.selection().descriptors.length, 0);
  assert.equal(boxes(panel.node).length, 1, 'only the "Unassigned only" filter is left');
});

test('an empty range says so, and has no rows', () => {
  const panel = R.createRangePanel();
  panel.setTree({ groups: [] });
  assert.equal(panel.hasRows, false);
  assert.match(panel.node.textContent, /No activity in this selection/);
});

test('text from the daemon is shown as text, never as markup', () => {
  const panel = R.createRangePanel();
  panel.setTree({ groups: [{ app: 'chrome', label: '<img src=x onerror=alert(1)>', seconds: 60, nodes: [node('<b>bold</b>', 60)] }] });
  assert.equal(findAll(panel.node, (n) => n.tagName === 'IMG' || n.tagName === 'B').length, 0);
  assert.match(panel.node.textContent, /<b>bold<\/b>/);
});

test('what was in front during a meeting is listed inside it, without a checkbox, and never selected on its own (SPEC 5.4)', async () => {
  const A = await import('../../kiply/web/activity_tree.js');
  const nested = (label, app, seconds) => node(label, seconds, { id: `meeting|teams|Sprint review > ${label}`, level: 'nested', nested: true, assignable: false, app, clause: null, track: 'foreground' });
  const tree = {
    groups: [{ app: 'meeting', label: 'Meetings', seconds: 3600, nodes: [node('Sprint review', 3600, { clause: { app: 'meeting', meeting_app: 'teams', meeting: 'Sprint review' }, children: [nested('VS Code · atlas', 'vscode', 2400), nested('Chrome · github.com', 'chrome', 600)] })] }],
  };
  const panel = R.createRangePanel();
  panel.setTree(tree, { open: true });
  const twist = twists(panel.node).find((b) => (b.getAttribute('aria-label') || '').includes('Sprint review'));
  assert.equal(twist.getAttribute('aria-expanded'), 'true', 'the meeting opens like any row with children');
  const t = panel.node.textContent;
  for (const part of ['Sprint review', 'VS Code · atlas', 'Chrome · github.com', 'included in the meeting', '40m']) assert.ok(t.includes(part), `${part} in ${t}`);
  assert.deepEqual(boxes(panel.node).map((b) => b.getAttribute('aria-label') || '').filter((l) => l.startsWith('Select ') && !l.startsWith('Select all')), ['Select Sprint review'], 'only the meeting can be ticked');
  const row = findAll(panel.node, (n) => (n.attrs.get('class') || '').includes('is-nested'))[0];
  assert.match(row.getAttribute('title'), /part of the meeting: it is counted, assigned and pushed with the meeting, never on its own/);
  const g = tree.groups[0];
  const keys = new Set([A.contextKey(g, g.nodes[0]), A.detailKey(g, g.nodes[0], g.nodes[0].children[0], 0)]);
  const sel = A.selectionDescriptors(tree, keys);
  assert.deepEqual(sel.clauses, [g.nodes[0].clause]);
  const onlyNested = A.selectionDescriptors(tree, new Set([A.detailKey(g, g.nodes[0], g.nodes[0].children[0], 0)]));
  assert.deepEqual(onlyNested.descriptors, [], 'a nested row selects nothing');
});
