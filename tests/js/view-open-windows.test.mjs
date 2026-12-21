// Open windows panel: snapshot normalisation, multi-select to one rule, cursor mode, failures.
// Run: node --test tests/js/view-open-windows.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const O = await import('../../kiply/web/views/open_windows.js');
const UI = await import('../../kiply/web/ui.js');

const snapshotResp = () => ({
  ts: 1764754000,
  groups: [
    {
      app: 'chrome', label: 'Chrome', items: [
        { id: 'w1', kind: 'tab', label: 'github.com', clause: { app: 'chrome', domain: 'github.com' }, count: 3, focused: true },
        { id: 'w2', kind: 'tab', label: 'youtube.com', clause: { app: 'chrome', domain: 'youtube.com' }, audible: true },
        { id: 'w3', kind: 'tab', label: 'Some <b>tab</b>', clause: null },
      ],
    },
    {
      app: 'vscode', label: 'VS Code', items: [
        { id: 'w4', kind: 'window', label: 'atlas', sub: 'task/apex-17', clause: { app: 'vscode', project: 'atlas' } },
        { id: 'w5', kind: 'window', label: 'atlas (second window)', clause: { app: 'vscode', project: 'atlas' } },
      ],
    },
    { app: 'empty', items: [] },
  ],
});

const byLabel = (root, tag, label) => findAll(root, (n) => n.tagName === tag && n.getAttribute('aria-label') === label)[0];
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.includes(text));
const settle = (ms = 10) => new Promise((r) => setTimeout(r, ms));
const tick = (box, on = true) => { box.checked = on; box.dispatchEvent(new globalThis.Event('change')); };

// ------------------------------------------------------------------------------------------ pure logic

test('normalizeOpenSnapshot: documented shape, ids, flags, selectable only with a clause', () => {
  const s = O.normalizeOpenSnapshot(snapshotResp());
  assert.equal(s.ts, 1764754000);
  assert.deepEqual(s.groups.map((g) => [g.app, g.label, g.items.length]), [['chrome', 'Chrome', 3], ['vscode', 'VS Code', 2]], 'empty groups vanish');
  const [gh, yt, none] = s.groups[0].items;
  assert.deepEqual([gh.id, gh.selectable, gh.count, gh.focused, gh.audible], ['chrome|w1', true, 3, true, false]);
  assert.deepEqual([yt.audible, yt.focused, yt.count], [true, false, null]);
  assert.deepEqual([none.selectable, none.clause], [false, null]);
  assert.equal(s.groups[1].items[0].sub, 'task/apex-17');
});

test('normalizeOpenSnapshot tolerates naming variants and junk', () => {
  const v = O.normalizeOpenSnapshot({ apps: [{ app: 'chrome', tabs: [{ title: 'Docs', domain: 'x.org', tabs: 2, active: true, clause: { app: 'chrome', domain: 'x.org' } }] }] });
  assert.equal(v.groups.length, 1);
  const it = v.groups[0].items[0];
  assert.deepEqual([it.label, it.count, it.focused, it.selectable], ['Docs', 2, true, true]);
  assert.match(it.id, /^chrome\|#/);
  assert.equal(v.groups[0].label.length > 0, true, 'the group label falls back to the app name');
  for (const bad of [null, undefined, 5, 'x', [], {}, { groups: 'no' }, { groups: [null, 3, { app: 'a', items: [null, 4] }] }]) {
    assert.deepEqual(O.normalizeOpenSnapshot(bad).groups, []);
  }
  assert.equal(O.normalizeOpenSnapshot({ ts: 'x', groups: [] }).ts, null);
  // a label is always produced, falling back to the clause description
  const lbl = O.normalizeOpenSnapshot({ groups: [{ app: 'vscode', items: [{ clause: { app: 'vscode', project: 'p' } }] }] }).groups[0].items[0].label;
  assert.ok(lbl.length > 0);
});

test('normalizeOpenSnapshot keeps ids unique when every group numbers its items from 1', () => {
  const s = O.normalizeOpenSnapshot({ groups: [
    { app: 'vscode', items: [{ id: '1', label: 'a', clause: { app: 'vscode', project: 'a' } }, { id: '1', label: 'dup', clause: { app: 'vscode', project: 'd' } }] },
    { app: 'chrome', items: [{ id: '1', label: 'b', clause: { app: 'chrome', domain: 'b.com' } }] },
  ] });
  const ids = s.groups.flatMap((g) => g.items.map((i) => i.id));
  assert.equal(new Set(ids).size, 3);
  assert.equal(O.selectedClauses(s, new Set([ids[2]])).items.length, 1, 'picking one row never picks its namesakes');
});

test('mergeDayTabs merges domains across windows and sorts by focus time', () => {
  const merged = O.mergeDayTabs([
    { window: 1, domains: [{ domain: 'a.com', count: 2, focused_s: 30 }, { domain: 'b.com', count: 1, focused_s: 600, audible: true }] },
    { window: 2, domains: [{ domain: 'a.com', count: 1, focused_s: 90 }, { domain: '', count: 5 }, null] },
    null,
  ]);
  assert.deepEqual(merged, [
    { domain: 'b.com', count: 1, focused_s: 600, audible: true },
    { domain: 'a.com', count: 3, focused_s: 120, audible: false },
  ]);
  assert.deepEqual(O.mergeDayTabs(undefined), []);
  assert.deepEqual(O.mergeDayTabs('x'), []);
});

test('selectedClauses and clauseDescriptors drop duplicates and unselectable rows', () => {
  const s = O.normalizeOpenSnapshot(snapshotResp());
  const sel = O.selectedClauses(s, new Set(['chrome|w1', 'chrome|w3', 'vscode|w4', 'vscode|w5', 'nope']));
  assert.deepEqual(sel.items.map((i) => i.id), ['chrome|w1', 'vscode|w4', 'vscode|w5'], 'w3 has no clause');
  assert.equal(sel.clauses.length, 2, 'w4 and w5 share one clause');
  const d = O.clauseDescriptors(sel.items);
  assert.deepEqual(d, [
    { clause: { app: 'chrome', domain: 'github.com' }, label: 'github.com', seconds: null, checked: true },
    { clause: { app: 'vscode', project: 'atlas' }, label: 'atlas', seconds: null, checked: true },
  ]);
  // clauses that differ only inside a matcher ({op, value}) are different clauses
  const gh = (value) => ({ app: 'chrome', domain: 'github.com', url: { op: 'prefix', value } });
  assert.equal(O.clauseDescriptors([{ clause: gh('github.com/a/b'), label: 'a/b' }, { clause: gh('github.com/c/d'), label: 'c/d' }, { clause: gh('github.com/a/b'), label: 'again' }]).length, 2);
  // key order inside a clause does not matter
  assert.equal(O.clauseDescriptors([{ clause: { a: 1, b: 2 }, label: 'x' }, { clause: { b: 2, a: 1 }, label: 'y' }]).length, 1);
});

// ------------------------------------------------------------------------------------------ panel

async function mountPanel({ resp = snapshotResp, onChange, onNeverRecord } = {}) {
  resetBody();
  UI.state.day = '2026-12-03';
  const calls = installFetch({ 'GET /api/open': (q) => (typeof resp === 'function' ? resp(q) : resp) });
  const dialogs = [];
  let result = { changed: true };
  O.deps.openAssignDialog = async (a) => { dialogs.push(a); return result; };
  const host = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(host);
  const panel = O.mountOpenWindows(host, { onChange, onNeverRecord });
  await panel.refresh();
  return { panel, host, calls, dialogs, setResult: (r) => { result = r; } };
}

test('panel: groups, rows, badges and the empty-clause row render without HTML injection', async () => {
  const { panel, host } = await mountPanel();
  try {
    const text = host.textContent;
    assert.ok(text.includes('Chrome') && text.includes('VS Code'));
    assert.ok(text.includes('3 tabs') && text.includes('in front') && text.includes('audio'));
    assert.ok(text.includes('Some <b>tab</b>'), 'titles are text, never markup');
    assert.equal(findAll(host, (n) => n.tagName === 'B').length, 0);
    assert.equal(byLabel(host, 'INPUT', 'Select Some <b>tab</b>').disabled, true, 'no clause: nothing to build a rule from');
    assert.equal(buttons(host, 'Create rule').filter((b) => b.getAttribute('aria-label') === 'Create rule for Some <b>tab</b>').length, 0);
    assert.match(host.textContent, /Windows and browser tabs open now \(\d\d:\d\d:\d\d\)/);
    assert.equal(host.querySelector('.ow-bar').hidden, true);
  } finally {
    panel.destroy();
  }
});

test('panel: per-row Create rule opens the dialog with one clause, a persistent default and this week as scope', async () => {
  const { panel, host, dialogs } = await mountPanel();
  try {
    byLabel(host, 'BUTTON', 'Create rule for github.com').click();
    await settle();
    assert.equal(dialogs.length, 1);
    const a = dialogs[0];
    assert.deepEqual(a.clauses, [{ clause: { app: 'chrome', domain: 'github.com' }, label: 'github.com', seconds: null, checked: true }]);
    assert.equal(a.label, 'github.com');
    assert.equal(a.ranges, null);
    assert.deepEqual(a.defaults, { persist: true });
    assert.deepEqual(a.scope, { from: '2026-11-30', to: '2026-12-03' });
  } finally {
    panel.destroy();
  }
});

test('panel: ticking several rows offers ONE rule built from all of them; a changed result clears the ticks and calls onChange', async () => {
  let changed = 0;
  const { panel, host, dialogs, setResult } = await mountPanel({ onChange: () => { changed += 1; } });
  try {
    const bar = host.querySelector('.ow-bar');
    tick(byLabel(host, 'INPUT', 'Select github.com'));
    assert.equal(bar.hidden, false);
    assert.ok(buttons(bar, 'Create rule').length === 1, 'one row: "Create rule"');
    tick(byLabel(host, 'INPUT', 'Select youtube.com'));
    tick(byLabel(host, 'INPUT', 'Select atlas'));
    tick(byLabel(host, 'INPUT', 'Select atlas (second window)'));
    assert.match(bar.textContent, /4 selected/);
    buttons(bar, 'Create one rule from 4')[0].click();
    await settle();
    const a = dialogs.at(-1);
    assert.equal(a.clauses.length, 3, 'the two atlas windows share one clause');
    assert.equal(a.label, '3 open windows');
    assert.equal(changed, 1);
    assert.equal(host.querySelector('.ow-bar').hidden, true);
    assert.equal(byLabel(host, 'INPUT', 'Select github.com').checked, false);
    // a dismissed dialog changes nothing
    setResult({ changed: false });
    tick(byLabel(host, 'INPUT', 'Select github.com'));
    buttons(host.querySelector('.ow-bar'), 'Create rule')[0].click();
    await settle();
    assert.equal(changed, 1);
    assert.equal(byLabel(host, 'INPUT', 'Select github.com').checked, true, 'the ticks stay when nothing was saved');
    buttons(host.querySelector('.ow-bar'), 'Clear')[0].click();
    assert.equal(host.querySelector('.ow-bar').hidden, true);
  } finally {
    panel.destroy();
  }
});

test('panel: the cursor mode is disabled until a cursor exists, asks for that moment, and falls back to now', async () => {
  const { panel, host, calls } = await mountPanel();
  try {
    const cur = () => host.querySelector('.seg').querySelectorAll('button')[1];
    assert.equal(cur().hasAttribute('disabled'), true);
    cur().click(); // ignored
    await settle();
    assert.equal(calls.filter((c) => c.path === '/api/open').length, 1);
    panel.setCursor(1764745800.4);
    assert.equal(cur().hasAttribute('disabled'), false);
    assert.match(cur().textContent, /^At \d\d:\d\d$/);
    cur().click();
    await settle();
    const last = calls.filter((c) => c.path === '/api/open').at(-1);
    assert.deepEqual(last.query, { ts: '1764745800' }, 'whole seconds');
    assert.equal(cur().getAttribute('aria-pressed'), 'true');
    assert.match(host.textContent, /open at \d\d:\d\d\./);
    // moving the cursor while in cursor mode refreshes
    panel.setCursor(1764746000);
    await settle();
    assert.equal(calls.filter((c) => c.path === '/api/open').at(-1).query.ts, '1764746000');
    // removing the cursor falls back to Now on the next refresh
    panel.setCursor(null);
    await panel.refresh();
    assert.equal(host.querySelector('.seg').querySelectorAll('button')[0].getAttribute('aria-pressed'), 'true');
    assert.deepEqual(calls.filter((c) => c.path === '/api/open').at(-1).query, {});
  } finally {
    panel.destroy();
  }
});

test('panel: empty answer, failing daemon and the browser-domains list', async () => {
  const empty = await mountPanel({ resp: { groups: [] } });
  assert.ok(empty.host.textContent.includes('No open windows are known right now.'));
  empty.panel.setCursor(1764745800);
  empty.panel.destroy();
  const bad = await mountPanel({ resp: () => ({ __status: 500, json: { error: { code: 'x', message: 'nothing today' } } }) });
  assert.ok(bad.host.textContent.includes('Could not load the open windows: nothing today'));
  bad.panel.destroy();
  const { panel, host } = await mountPanel();
  try {
    assert.equal(host.querySelector('details').hidden, true);
    panel.setDayTabs([{ domains: [{ domain: 'a.com', count: 1, focused_s: 120 }, { domain: 'b.com', count: 4 }] }]);
    const d = host.querySelector('details');
    assert.equal(d.hidden, false);
    assert.match(d.textContent, /Browser sites seen today \(2\)/);
    assert.ok(d.textContent.includes('1 tab · 2m'));
    assert.ok(d.textContent.includes('4 tabs'));
    panel.setDayTabs([]);
    assert.equal(host.querySelector('details').hidden, true);
  } finally {
    panel.destroy();
  }
});

test('panel: with a Never record handler every site of the day list gets a button for exactly that domain, without one it gets none', async () => {
  const asked = [];
  const { panel, host } = await mountPanel({ onNeverRecord: (domain) => asked.push(domain) });
  try {
    panel.setDayTabs([{ domains: [{ domain: 'a.com', count: 1, focused_s: 120 }, { domain: '<b>evil</b>.example', count: 4 }] }]);
    const list = host.querySelector('details');
    const btns = buttons(list, 'Never record');
    assert.deepEqual(btns.map((b) => b.getAttribute('aria-label')), ['Never record a.com', 'Never record <b>evil</b>.example'], 'most focused time first, and the label names the site');
    btns[0].click();
    assert.deepEqual(asked, ['a.com']);
    btns[1].click();
    assert.deepEqual(asked, ['a.com', '<b>evil</b>.example'], 'the host decides whether it is writable; the panel passes the text through untouched');
    assert.equal(findAll(host, (n) => n.tagName === 'B').length, 0, 'a hostile domain stays text');
    // a refresh of the day list keeps one button per site, not more
    panel.setDayTabs([{ domains: [{ domain: 'a.com', count: 2, focused_s: 300 }] }]);
    assert.equal(buttons(host.querySelector('details'), 'Never record').length, 1);
  } finally {
    panel.destroy();
  }
  const plain = await mountPanel();
  try {
    plain.panel.setDayTabs([{ domains: [{ domain: 'a.com', count: 1 }] }]);
    assert.equal(buttons(plain.host.querySelector('details'), 'Never record').length, 0, 'the routable view has nothing to write settings with');
  } finally {
    plain.panel.destroy();
  }
});

test('panel: a slow earlier request never overwrites a newer one, and destroy detaches the node', async () => {
  resetBody();
  UI.state.day = '2026-12-03';
  let n = 0;
  const releases = [];
  installFetch({
    'GET /api/open': () => new Promise((res) => {
      n += 1;
      const mine = n;
      releases.push(() => res({ groups: [{ app: 'chrome', items: [{ id: `x${mine}`, label: `reply ${mine}`, clause: { app: 'chrome', domain: `d${mine}.com` } }] }] }));
    }),
  });
  const host = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(host);
  const panel = O.mountOpenWindows(host, {});
  const p1 = panel.refresh();
  const p2 = panel.refresh();
  await settle();
  releases[1]();
  await p2;
  releases[0]();
  await p1;
  assert.ok(host.textContent.includes('reply 2') && !host.textContent.includes('reply 1'));
  panel.destroy();
  assert.equal(host.childNodes.length, 0);
  await panel.refresh(); // harmless after destroy
});

test('the routable view follows the shell contract', async () => {
  const v = O.default;
  assert.equal(v.id, 'open_windows');
  assert.equal(typeof v.render, 'function');
  assert.equal(typeof v.destroy, 'function');
  resetBody();
  UI.state.day = '2026-12-03';
  installFetch({ 'GET /api/open': () => snapshotResp() });
  const host = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(host);
  await v.render(host, {});
  assert.equal(host.querySelector('h1').textContent, 'Open windows');
  assert.ok(host.textContent.includes('github.com'));
  v.destroy();
  assert.equal(findAll(host, (n) => (n.attrs.get('class') || '').includes('ow-panel')).length, 0);
});
