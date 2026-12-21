// DEF-3: a date input fires `change` after every segment edit once it holds a valid date, and the Assign view answered each one with a
// navigation that rebuilt the whole view: the input was detached and focus fell to <body> after the first typed segment, so a date could
// only be set with the picker. The range inputs now apply the range once the user stops editing (a short pause, Enter, or leaving the
// pair of inputs) and update the view in place, so the input that is being typed in is never replaced and keeps focus.
// Run: node --test tests/js/assign-range-input.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const A = await import('../../kiply/web/views/assign.js');
const UI = await import('../../kiply/web/ui.js');

const settle = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const DELAY = 40;
const START = { from: '2026-11-30', to: '2026-12-02' };

const tree = () => ({
  from: START.from,
  to: START.to,
  groups: [{
    app: 'vscode', label: 'VS Code', seconds: 3600, assigned_s: 0, unassigned_s: 3600, ignored_s: 0, pushed_s: 0,
    nodes: [{ id: 'vscode|project=atlas', level: 'context', label: 'atlas', ctx_key: 'vscode|project=atlas', seconds: 3600, assigned_s: 0, unassigned_s: 3600, ignored_s: 0, clause: { app: 'vscode', project: 'atlas' }, assignment: null, children: [] }],
  }],
});

/** The shell's router for this view: a hash change throws the view away and renders it again into a new container (app.js route()). */
async function mount() {
  resetBody();
  UI.state.range = { ...START };
  const calls = installFetch({ 'GET /api/activities': () => tree(), 'GET /api/suggestions': () => ({ suggestions: [] }) });
  const seen = { navs: [], hashes: [], renders: 0, toasts: [] };
  const holder = { container: null };
  const render = async () => {
    seen.renders += 1;
    holder.container = globalThis.document.createElement('div');
    globalThis.document.body.appendChild(holder.container);
    await A.default.render(holder.container, {});
  };
  Object.assign(A.deps, {
    openAssignDialog: async () => ({ changed: false }),
    openBlockDialog: async () => ({ changed: false }),
    confirmDialog: async () => true,
    toast: (m, o) => { seen.toasts.push([m, o]); return { dismiss() {} }; },
    announceChange() {},
    rangeDelayMs: DELAY,
    replaceHash: (h) => seen.hashes.push(h),
    navigate: (hash) => {
      seen.navs.push(hash);
      const q = new URLSearchParams(hash.split('?')[1] || '');
      UI.state.range = { from: q.get('from'), to: q.get('to') };
      holder.container.remove();
      render();
    },
  });
  await render();
  const input = (label) => findAll(holder.container, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === label)[0];
  const activityCalls = () => calls.filter((c) => c.path === '/api/activities');
  return { calls, seen, holder, input, activityCalls, view: A.default };
}

const fire = (node, type, init) => node.dispatchEvent(new globalThis.Event(type, { bubbles: false, ...init }));
/** What a date input does while the user types: the value changes, then `input` and `change` fire (Chrome fires change per segment). */
const type = (node, value) => { node.value = value; fire(node, 'input'); fire(node, 'change'); };
const focused = (node) => globalThis.document.activeElement === node;

test('typing a date keeps the input in the page and in focus, and the range is applied when the user pauses', async () => {
  const { seen, holder, input, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    from.focus();
    type(from, '2026-11-02'); // the month segment, typed first: a valid date already
    type(from, '2026-12-01'); // then the day
    assert.equal(seen.navs.length, 0, 'no navigation while the user is still typing');
    assert.equal(seen.renders, 1, 'the view was not rebuilt');
    assert.equal(from.isConnected, true);
    assert.equal(focused(from), true, 'focus did not fall to <body>');
    assert.equal(activityCalls().length, 1, 'nothing was loaded for the half-typed date');
    await settle(DELAY + 60);
    assert.equal(seen.renders, 1, 'applying the range does not rebuild the view either');
    assert.equal(input('From date'), from, 'the same input element');
    assert.equal(from.isConnected, true);
    assert.equal(focused(from), true);
    assert.equal(from.value, '2026-12-01');
    assert.deepEqual(activityCalls().map((c) => c.query), [START, { from: '2026-12-01', to: '2026-12-02' }], 'one load, for the finished date');
    assert.equal(seen.hashes.at(-1), '#/assign?from=2026-12-01&to=2026-12-02', 'the address follows the range, without a history entry per keystroke');
    assert.deepEqual(UI.state.range, { from: '2026-12-01', to: '2026-12-02' });
    assert.match(holder.container.textContent, /Tue 1 Dec/, 'the heading shows the new range');
  } finally {
    view.destroy();
  }
});

test('Enter applies the range at once and keeps focus', async () => {
  const { seen, input, activityCalls, view } = await mount();
  try {
    const to = input('To date');
    to.focus();
    to.value = '2026-12-03';
    fire(to, 'keydown', { key: 'Enter' });
    assert.deepEqual(activityCalls().at(-1).query, { from: '2026-11-30', to: '2026-12-03' });
    assert.equal(seen.renders, 1);
    assert.equal(to.isConnected && focused(to), true);
    await settle(DELAY + 40);
    assert.equal(activityCalls().length, 2, 'the pending pause was cancelled: loaded once');
  } finally {
    view.destroy();
  }
});

test('leaving the inputs applies the range at once', async () => {
  const { input, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    from.focus();
    from.value = '2026-12-01';
    fire(from, 'blur', { relatedTarget: null });
    assert.deepEqual(activityCalls().at(-1).query, { from: '2026-12-01', to: '2026-12-02' });
  } finally {
    view.destroy();
  }
});

test('a From later than To is not swapped under the cursor: Tab to the other input, finish typing there, and the range is in order', async () => {
  const { seen, input, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    const to = input('To date');
    from.focus();
    type(from, '2026-12-03'); // later than To for a moment
    await settle(DELAY + 60);
    assert.equal(activityCalls().length, 1, 'a reversed range waits for the user instead of being put in order mid-typing');
    assert.equal(from.value, '2026-12-03');
    assert.equal(to.value, '2026-12-02');
    to.focus();
    fire(from, 'blur', { relatedTarget: to }); // Tab: still inside the pair
    assert.equal(activityCalls().length, 1, 'moving to the other input is not leaving');
    assert.equal(to.isConnected && focused(to), true);
    type(to, '2026-12-04');
    await settle(DELAY + 60);
    assert.deepEqual(activityCalls().at(-1).query, { from: '2026-12-03', to: '2026-12-04' });
    assert.equal(seen.renders, 1);
    assert.equal(to.isConnected && focused(to), true);
  } finally {
    view.destroy();
  }
});

test('a reversed range left as it is gets put in order when the user is done (Enter), and the inputs show it', async () => {
  const { input, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    const to = input('To date');
    from.focus();
    from.value = '2026-12-03';
    fire(from, 'keydown', { key: 'Enter' });
    assert.deepEqual(activityCalls().at(-1).query, { from: '2026-12-02', to: '2026-12-03' });
    assert.deepEqual([from.value, to.value], ['2026-12-02', '2026-12-03']);
  } finally {
    view.destroy();
  }
});

test('an empty, half-typed or unchanged date loads nothing', async () => {
  const { seen, input, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    type(from, '');
    type(from, '0002-11-30'); // the year segment, first digit typed
    fire(from, 'keydown', { key: 'Enter' });
    fire(from, 'blur', { relatedTarget: null });
    type(from, '2026-11-30'); // the range it already has
    fire(from, 'keydown', { key: 'Enter' });
    await settle(DELAY + 60);
    assert.equal(activityCalls().length, 1);
    assert.deepEqual(seen.hashes, []);
  } finally {
    view.destroy();
  }
});

test('the preset buttons still go through the router, and picking one drops a pending edit', async () => {
  const { seen, input, holder, activityCalls, view } = await mount();
  try {
    const from = input('From date');
    type(from, '2026-12-01');
    findAll(holder.container, (n) => n.tagName === 'BUTTON' && n.textContent === 'Last 7 days')[0].click();
    assert.match(seen.navs.at(-1), /^#\/assign\?from=\d{4}-\d{2}-\d{2}&to=\d{4}-\d{2}-\d{2}$/);
    await settle(DELAY + 60);
    const loads = activityCalls().map((c) => c.query.from);
    assert.equal(loads.includes('2026-12-01'), false, 'the discarded edit was not applied after the view was rebuilt');
  } finally {
    view.destroy();
  }
});

test('applying a range in place forgets the ticks of the old range and shows the tree of the new one', async () => {
  const { holder, input, activityCalls, view } = await mount();
  try {
    const sess = view._session();
    sess.selected = new Set(['vscode|vscode|project=atlas']);
    const from = input('From date');
    type(from, '2026-12-01');
    fire(from, 'keydown', { key: 'Enter' });
    assert.equal(sess.selected.size, 0, 'the selection belonged to the old range');
    assert.equal(sess.range.from, '2026-12-01');
    await settle(40);
    assert.equal(sess.content.hidden, false, 'the new tree is shown');
    assert.ok(holder.container.textContent.includes('atlas'));
    assert.equal(activityCalls().length, 2);
  } finally {
    view.destroy();
  }
});

test('leaving the view cancels a pending range', async () => {
  const { input, activityCalls, view } = await mount();
  const from = input('From date');
  type(from, '2026-12-01');
  view.destroy();
  await settle(DELAY + 60);
  assert.equal(activityCalls().length, 1);
});
