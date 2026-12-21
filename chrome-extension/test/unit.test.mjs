// Unit tests for the pure modules (no browser needed):  node --test chrome-extension/test/
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

import { sanitizeUrl, sanitizeTab, buildPayload, fitPayload } from '../lib/privacy.js';
import { enqueue, signatureOf, backoffMs, pruneStale } from '../lib/queue.js';
import { normalizeBaseUrl, sanitizeSettings, parsePairing, readPairingFile, resolveConfig, loadActiveConfig } from '../lib/config.js';

const S = { sendQueryStrings: false, trackIncognito: false, label: '' };
const tab = (o) => ({ id: 1, index: 0, active: true, pinned: false, audible: false, url: '', title: 'T', ...o });

test('http(s): query and fragment stripped by default', () => {
  assert.equal(sanitizeUrl('https://github.com/a/b/pull/482?token=abc&x=1#frag', S).url, 'https://github.com/a/b/pull/482');
  assert.equal(sanitizeUrl('https://example.com', S).url, 'https://example.com/');
  assert.equal(sanitizeUrl('http://localhost:3000/x/?q=1', S).url, 'http://localhost:3000/x/');
});

test('http(s): credentials never sent, even with query strings enabled', () => {
  const on = { ...S, sendQueryStrings: true };
  assert.equal(sanitizeUrl('https://user:pw@example.com/p?q=1#h', S).url, 'https://example.com/p');
  assert.equal(sanitizeUrl('https://user:pw@example.com/p?q=1#h', on).url, 'https://example.com/p?q=1#h');
});

test('internal schemes give null url and null title', () => {
  for (const u of [
    'chrome://settings/', 'chrome://newtab/', 'chrome-extension://abc/options.html', 'devtools://devtools/bundled/x.html?a=1',
    'about:blank', 'about:srcdoc', 'view-source:https://x.com/?a=1', 'data:text/html,hi', 'blob:https://x.com/1', 'javascript:alert(1)',
    'chrome-error://chromewebdata/', 'edge://settings', 'ftp://x/y',
  ]) {
    const t = sanitizeTab(tab({ url: u, title: 'secret title' }), false, S);
    assert.equal(t.url, null, u);
    assert.equal(t.title, null, u);
  }
});

test('file:// is reduced to file:/// + basename, query dropped', () => {
  assert.equal(sanitizeUrl('file:///home/rlee/secret/report%20v2.pdf', S).url, 'file:///report%20v2.pdf');
  assert.equal(sanitizeUrl('file:///tmp/a.html?x=1#y', { ...S, sendQueryStrings: true }).url, 'file:///a.html');
  const dir = sanitizeTab(tab({ url: 'file:///home/rlee/secret/', title: 'Index of /home/rlee/secret/' }), false, S);
  assert.equal(dir.url, 'file:///');
  assert.equal(dir.title, null);
  const f = sanitizeTab(tab({ url: 'file:///home/rlee/a.pdf', title: 'a.pdf' }), false, S);
  assert.equal(f.title, 'a.pdf');
});

test('incognito: url/title null unless trackIncognito', () => {
  const t = tab({ url: 'https://bank.example/account?id=1', title: 'My bank' });
  const off = sanitizeTab(t, true, S);
  assert.equal(off.url, null);
  assert.equal(off.title, null);
  assert.equal(off.active, true);
  const on = sanitizeTab(t, true, { ...S, trackIncognito: true });
  assert.equal(on.url, 'https://bank.example/account');
  assert.equal(on.title, 'My bank');
  // tab-level flag is honoured too
  assert.equal(sanitizeTab({ ...t, incognito: true }, false, S).url, null);
});

test('pendingUrl is used while a tab has not committed; empty -> null', () => {
  assert.equal(sanitizeTab(tab({ url: '', pendingUrl: 'https://a.com/x?y=1' }), false, S).url, 'https://a.com/x');
  assert.equal(sanitizeTab(tab({ url: '' }), false, S).url, null);
  assert.equal(sanitizeTab(tab({ url: 'not a url' }), false, S).url, null);
});

test('title is truncated', () => {
  const t = sanitizeTab(tab({ url: 'https://a.com/', title: 'x'.repeat(1000) }), false, S);
  assert.equal(t.title.length, 300);
});

test('buildPayload shape, ordering and focused_window_id', () => {
  const windows = [
    { id: 20, type: 'app', focused: false, incognito: false, state: 'normal', tabs: [tab({ id: 9, url: 'https://teams.microsoft.com/v2/?a=1', title: 'Chat | Teams' })] },
    { id: 12, type: 'normal', focused: true, incognito: false, state: 'maximized', tabs: [tab({ id: 4, index: 1, active: false, url: 'https://b.com/' }), tab({ id: 3, index: 0, url: 'https://a.com/p?q=1' })] },
  ];
  const p = buildPayload({ windows, settings: { ...S, label: 'Work' }, instance: 'u-1', ts: 1764770000.5, reason: 'tab' });
  assert.deepEqual(Object.keys(p), ['v', 'ts', 'reason', 'browser', 'instance', 'label', 'focused_window_id', 'windows']);
  assert.equal(p.v, 1);
  assert.equal(p.browser, 'chrome');
  assert.equal(p.label, 'Work');
  assert.equal(p.focused_window_id, 12);
  assert.deepEqual(p.windows.map((w) => w.id), [12, 20]);
  assert.deepEqual(p.windows[0].tabs.map((t) => t.id), [3, 4]);
  assert.deepEqual(Object.keys(p.windows[0]), ['id', 'type', 'focused', 'incognito', 'state', 'tabs']);
  assert.deepEqual(Object.keys(p.windows[0].tabs[0]), ['id', 'index', 'active', 'pinned', 'audible', 'url', 'title']);
  assert.equal(p.windows[1].type, 'app');
  const none = buildPayload({ windows: [{ ...windows[0] }], settings: S, instance: 'u', ts: 1, reason: 'focus' });
  assert.equal(none.focused_window_id, null);
  assert.equal(none.label, null);
  assert.equal(buildPayload({ windows: [], settings: S, instance: 'u', ts: 1, reason: 'heartbeat' }).windows.length, 0);
});

test('buildPayload never marks two windows focused (headless reports all as focused)', () => {
  const w = (id) => ({ id, type: 'normal', focused: true, incognito: false, state: 'normal', tabs: [tab({ id: id * 10 })] });
  const p = buildPayload({ windows: [w(5), w(7), w(9)], settings: S, instance: 'u', ts: 1, reason: 'tab', lastFocusedId: 7 });
  assert.equal(p.focused_window_id, 7);
  assert.deepEqual(p.windows.map((x) => x.focused), [false, true, false]);
  const q = buildPayload({ windows: [w(5), w(7)], settings: S, instance: 'u', ts: 1, reason: 'tab', lastFocusedId: 99 });
  assert.equal(q.focused_window_id, 5);
  assert.equal(q.windows.filter((x) => x.focused).length, 1);
});

test('fitPayload shrinks oversized payloads but keeps active tabs', () => {
  // 40 windows of 100 tabs (the daemon's per-window limit): a payload the daemon could accept but for its size.
  const windows = Array.from({ length: 40 }, (_, w) => ({
    id: w + 1, type: 'normal', focused: w === 0, incognito: false, state: 'normal',
    tabs: Array.from({ length: 100 }, (_, i) => ({ id: w * 1000 + i, index: i, active: i === 0, pinned: false, audible: false, url: `https://example.com/${w}/${i}`, title: 'y'.repeat(200) })),
  }));
  const p = { v: 1, ts: 1, reason: 'heartbeat', browser: 'chrome', instance: 'u', label: null, focused_window_id: 1, windows };
  const max = 900 * 1024;
  const size = (x) => Buffer.byteLength(JSON.stringify(x));
  assert.ok(size(p) > max);
  const f = fitPayload(p, max, size);
  assert.ok(size(f) <= max, `size ${size(f)}`);
  assert.equal(f.windows[0].tabs[0].title.length, 200); // active tab intact
  assert.equal(f.windows[0].tabs[1].title, null);
  const small = { ...p, windows: [] };
  assert.equal(fitPayload(small, max, size), small);
});

// ---- the daemon's bounds (docs/CONTRACT-ingest.md): at most 100 tabs per window, 300 windows ----------
// The daemon answers 400 for the WHOLE payload when one window is over the limit, and the extension never
// retries a 400, so the collector itself must never emit such a payload.

const MAX_TABS = 100;
const MAX_WINDOWS = 300;
const bigWindow = (id, n, { active = 0, pinned = [], audible = [], focused = false } = {}) => ({
  id, type: 'normal', focused, incognito: false, state: 'normal',
  tabs: Array.from({ length: n }, (_, i) => tab({ id: id * 100000 + i, index: i, active: i === active, pinned: pinned.includes(i), audible: audible.includes(i), url: `https://example.com/${i}`, title: `t${i}` })),
});
const build = (windows, extra = {}) => buildPayload({ windows, settings: S, instance: 'u', ts: 1, reason: 'tab', ...extra });
// Every invariant the daemon and its mock server check, plus "indexes are the browser's own".
function assertAcceptable(p, originals) {
  assert.ok(p.windows.length <= MAX_WINDOWS, `${p.windows.length} windows`);
  assert.equal(p.windows.filter((w) => w.focused).length, p.focused_window_id === null ? 0 : 1);
  if (p.focused_window_id !== null) assert.equal(p.windows.find((w) => w.focused).id, p.focused_window_id);
  for (const w of p.windows) {
    assert.ok(w.tabs.length <= MAX_TABS, `window ${w.id}: ${w.tabs.length} tabs`);
    if (w.tabs.length) assert.equal(w.tabs.filter((t) => t.active).length, 1, `window ${w.id} must keep exactly one active tab`);
    for (let i = 1; i < w.tabs.length; i++) assert.ok(w.tabs[i - 1].index < w.tabs[i].index, 'indexes ascend');
    const src = originals && originals.find((o) => o.id === w.id);
    if (src) for (const t of w.tabs) assert.equal(src.tabs[t.index].id, t.id, 'a kept tab keeps its own index and id');
  }
}

test('a window of 101, 500 or 5000 tabs is cut to 100: the active tab and its neighbours stay', () => {
  for (const n of [101, 500, 5000]) {
    const w = bigWindow(7, n, { active: Math.floor(n / 2), focused: true });
    const p = build([w]);
    assertAcceptable(p, [w]);
    const tabs = p.windows[0].tabs;
    assert.equal(tabs.length, MAX_TABS, `n=${n}`);
    const kept = new Set(tabs.map((t) => t.index));
    const a = Math.floor(n / 2);
    assert.ok(kept.has(a), 'the active tab is kept');
    for (let d = -45; d <= 45; d++) assert.ok(kept.has(a + d), `n=${n}: the neighbour at ${d} is kept`);
    assert.equal(tabs.find((t) => t.active).index, a);
    assert.equal(p.focused_window_id, 7);
    assert.equal(p.windows[0].focused, true);
  }
});

test('tab clamp at the edges of the strip keeps the tabs nearest the active one', () => {
  const first = build([bigWindow(1, 250, { active: 0 })]).windows[0].tabs.map((t) => t.index);
  assert.deepEqual(first, Array.from({ length: MAX_TABS }, (_, i) => i));
  const last = build([bigWindow(1, 250, { active: 249 })]).windows[0].tabs.map((t) => t.index);
  assert.deepEqual(last, Array.from({ length: MAX_TABS }, (_, i) => 150 + i));
});

test('tab clamp keeps audible and pinned tabs ahead of mere neighbours', () => {
  const w = bigWindow(1, 500, { active: 300, pinned: [0, 1, 2], audible: [450, 10] });
  const tabs = build([w]).windows[0].tabs;
  assert.equal(tabs.length, MAX_TABS);
  const kept = new Set(tabs.map((t) => t.index));
  for (const i of [0, 1, 2, 10, 450, 300]) assert.ok(kept.has(i), `tab ${i} is kept`);
  // the remaining slots go to the tabs nearest the active one
  for (let d = -46; d <= 46; d++) assert.ok(kept.has(300 + d), `neighbour ${d}`);
  assertAcceptable(build([w]), [w]);
});

test('tab clamp holds even with more than 100 pinned or audible tabs (the active tab still wins a slot)', () => {
  const all = Array.from({ length: 150 }, (_, i) => i);
  for (const key of ['pinned', 'audible']) {
    const w = bigWindow(1, 400, { active: 250, [key]: all });
    const p = build([w]);
    assertAcceptable(p, [w]);
    assert.equal(p.windows[0].tabs.length, MAX_TABS);
    assert.ok(p.windows[0].tabs.some((t) => t.active && t.index === 250), `${key}: the active tab is kept`);
  }
  const both = bigWindow(1, 400, { active: 250, pinned: all, audible: all.map((i) => i + 100) });
  assertAcceptable(build([both]), [both]);
  assert.ok(build([both]).windows[0].tabs.some((t) => t.active));
});

test('tab clamp: a window of exactly 100 tabs, and small windows next to a big one, are untouched', () => {
  const exact = bigWindow(1, MAX_TABS, { active: 50 });
  const small = bigWindow(2, 3, { active: 1, focused: true });
  const big = bigWindow(3, 400, { active: 200 });
  const p = build([big, exact, small]);
  assertAcceptable(p, [big, exact, small]);
  assert.deepEqual(p.windows.map((w) => w.id), [1, 2, 3]);
  assert.deepEqual(p.windows[0].tabs.map((t) => t.index), Array.from({ length: MAX_TABS }, (_, i) => i));
  assert.deepEqual(p.windows[1].tabs.map((t) => t.id), small.tabs.map((t) => t.id));
  assert.equal(p.windows[2].tabs.length, MAX_TABS);
  assert.equal(p.focused_window_id, 2);
});

test('tab clamp: sanitising still applies to the kept tabs (incognito, internal pages)', () => {
  const w = bigWindow(1, 300, { active: 5 });
  w.incognito = true;
  const p = build([w]);
  assert.equal(p.windows[0].tabs.length, MAX_TABS);
  assert.ok(p.windows[0].tabs.every((t) => t.url === null && t.title === null));
});

test('tab clamp: no tab marked active (a window being created) still gives at most 100 tabs', () => {
  const w = bigWindow(1, 250, { active: -1 });
  const p = build([w]);
  assert.equal(p.windows[0].tabs.length, MAX_TABS);
  assert.ok(p.windows[0].tabs.every((t) => !t.active));
});

test('tab clamp is deterministic and never exceeds the bound for scrambled input (randomised)', () => {
  let seed = 12345;
  const rnd = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
  for (let round = 0; round < 60; round++) {
    const n = MAX_TABS + 1 + rnd(400);
    const pinned = Array.from({ length: rnd(160) }, () => rnd(n));
    const audible = Array.from({ length: rnd(160) }, () => rnd(n));
    const w = bigWindow(9, n, { active: rnd(n), pinned, audible });
    for (let i = w.tabs.length - 1; i > 0; i--) { const j = rnd(i + 1); [w.tabs[i], w.tabs[j]] = [w.tabs[j], w.tabs[i]]; } // Chrome promises no order
    const p = build([w], { reason: 'tab' });
    assertAcceptable(p, [{ ...w, tabs: [...w.tabs].sort((a, b) => a.index - b.index) }]);
    assert.deepEqual(build([w]).windows, p.windows);
    assert.equal(p.windows[0].tabs.length, MAX_TABS);
  }
});

test('301 or more windows are cut to 300: the focused window and non-empty windows stay', () => {
  const windows = Array.from({ length: 450 }, (_, i) => bigWindow(i + 1, i % 2 === 0 ? 0 : 2, { active: 0 })); // odd ids have tabs
  // the focused window has the highest id, so a plain "first 300 by id" cut would lose it
  windows[449].focused = true;
  const p = build(windows);
  assertAcceptable(p, windows);
  assert.equal(p.windows.length, MAX_WINDOWS);
  assert.equal(p.focused_window_id, 450);
  assert.ok(p.windows.some((w) => w.id === 450 && w.focused));
  const nonEmpty = windows.filter((w) => w.tabs.length).length;
  assert.ok(nonEmpty < MAX_WINDOWS, 'the fixture keeps a few empty windows in range');
  const keptIds = new Set(p.windows.map((w) => w.id));
  for (const w of windows) if (w.tabs.length) assert.ok(keptIds.has(w.id), `non-empty window ${w.id} is kept`);
  assert.deepEqual(p.windows.map((w) => w.id), [...p.windows.map((w) => w.id)].sort((a, b) => a - b));
});

test('301 windows with no focused window still give 300 and focused_window_id null', () => {
  const windows = Array.from({ length: 301 }, (_, i) => bigWindow(i + 1, 1));
  const p = build(windows);
  assert.equal(p.windows.length, MAX_WINDOWS);
  assert.equal(p.focused_window_id, null);
  assert.ok(p.windows.every((w) => !w.focused));
});

test('exactly 300 windows are not cut', () => {
  const windows = Array.from({ length: MAX_WINDOWS }, (_, i) => bigWindow(i + 1, 2));
  assert.equal(build(windows).windows.length, MAX_WINDOWS);
});

// ---- WIN: the focused window must reach the daemon whatever the number of windows -----------------------
// The extension cuts only above the daemon's 300 and then keeps the focused window first; the daemon keeps
// every window it is sent (its browser cap equals the ingest limit: see BoundsStayInSync and
// RealDaemon.test_the_focused_window_of_a_big_sample_is_stored in test_real_daemon.py).

test('WIN: 120 windows are sent whole, the focused window with the highest id included', () => {
  const windows = Array.from({ length: 120 }, (_, i) => bigWindow(i + 1, 1, { focused: i === 119 }));
  const p = build(windows, { lastFocusedId: 120 });
  assertAcceptable(p, windows);
  assert.deepEqual(p.windows.map((w) => w.id), windows.map((w) => w.id));
  assert.equal(p.focused_window_id, 120);
  assert.equal(p.windows.find((w) => w.id === 120).focused, true);
});

test('WIN: the focused window survives the 300 cut wherever it sits and whatever it holds', () => {
  // Every other window has tabs, so "windows with tabs" alone overfill the cut and only the focus rank can
  // save the focused one; an empty focused window must still beat windows that have tabs.
  for (const tabs of [0, 1, 3]) {
    for (const at of [0, 1, 149, 298, 299, 300, 301, 449]) {
      const windows = Array.from({ length: 450 }, (_, i) => bigWindow(i + 1, i === at ? tabs : 2, { focused: i === at }));
      for (const order of [windows, [...windows].reverse()]) { // Chrome promises no order
        const p = build(order);
        const id = at + 1;
        const where = `focused id ${id} with ${tabs} tabs`;
        assert.equal(p.windows.length, MAX_WINDOWS, where);
        assert.equal(p.focused_window_id, id, where);
        assert.deepEqual(p.windows.filter((w) => w.focused).map((w) => w.id), [id], where);
        assertAcceptable(p, windows);
      }
    }
  }
});

test('WIN: with every window reporting focus (headless Chrome) the last focused one survives the cut', () => {
  const windows = Array.from({ length: 400 }, (_, i) => bigWindow(i + 1, 2, { focused: true }));
  for (const last of [1, 150, 399, 400]) {
    const p = build(windows, { lastFocusedId: last });
    assert.equal(p.windows.length, MAX_WINDOWS, `last ${last}`);
    assert.equal(p.focused_window_id, last, `last ${last}`);
    assert.deepEqual(p.windows.filter((w) => w.focused).map((w) => w.id), [last], `last ${last}`);
  }
  // Without a hint the lowest id is the one chosen, and it is kept as well.
  const p = build(windows);
  assert.equal(p.focused_window_id, 1);
  assert.ok(p.windows.some((w) => w.id === 1 && w.focused));
});

test('queue: coalesces unchanged periods, keeps first and latest', () => {
  const lim = { maxItems: 300, maxBytes: 3e6 };
  const mk = (ts, url = 'https://a.com/') => ({ v: 1, ts, reason: 'heartbeat', windows: [{ id: 1, tabs: [{ url }] }] });
  let q = [];
  for (let i = 0; i < 10; i++) q = enqueue(q, mk(i), lim).queue;
  assert.equal(q.length, 2);
  assert.equal(q[0].ts, 0);
  assert.equal(q[1].ts, 9);
  q = enqueue(q, mk(10, 'https://b.com/'), lim).queue; // change -> appended
  assert.equal(q.length, 3);
  assert.notEqual(signatureOf(q[0]), signatureOf(q[2]));
});

test('queue: bounded by items and by bytes, oldest dropped first', () => {
  let q = [];
  let dropped = 0;
  for (let i = 0; i < 50; i++) {
    const r = enqueue(q, { ts: i, v: 1, windows: [{ id: i }] }, { maxItems: 10, maxBytes: 1e9 });
    q = r.queue;
    dropped += r.dropped;
  }
  assert.equal(q.length, 10);
  assert.equal(q[0].ts, 40);
  assert.equal(dropped, 40);
  let b = [];
  for (let i = 0; i < 20; i++) b = enqueue(b, { ts: i, pad: 'z'.repeat(1000), windows: [{ id: i }] }, { maxItems: 1000, maxBytes: 5000 }).queue;
  assert.ok(JSON.stringify(b).length <= 5000);
  assert.equal(b[b.length - 1].ts, 19);
});

test('backoff table', () => {
  const t = [2000, 4000, 8000];
  assert.equal(backoffMs(0, t), 0);
  assert.equal(backoffMs(1, t), 2000);
  assert.equal(backoffMs(3, t), 8000);
  assert.equal(backoffMs(99, t), 8000);
});

test('queue: stale samples (older than the daemon accepts) are pruned from the front', () => {
  const q = [{ ts: 100 }, { ts: 200 }, { ts: 900 }, { ts: 1000 }];
  const r = pruneStale(q, 1000, 570);
  assert.equal(r.dropped, 2);
  assert.deepEqual(r.queue.map((x) => x.ts), [900, 1000]);
  const same = pruneStale(r.queue, 1000, 570);
  assert.equal(same.dropped, 0);
  assert.equal(same.queue, r.queue); // untouched queue is returned as is
  assert.equal(pruneStale([], 1000, 570).dropped, 0);
  assert.equal(pruneStale([{ ts: 430 }], 1000, 570).dropped, 0); // exactly at the limit is kept
  assert.equal(pruneStale([{ ts: 429 }], 1000, 570).dropped, 1);
});

test('loopback pinning: exactly http://127.0.0.1[:port] or http://localhost[:port]', () => {
  assert.equal(normalizeBaseUrl('http://127.0.0.1:8731'), 'http://127.0.0.1:8731');
  assert.equal(normalizeBaseUrl('http://127.0.0.1:8731/'), 'http://127.0.0.1:8731');
  assert.equal(normalizeBaseUrl('  http://localhost:8731/  '), 'http://localhost:8731');
  assert.equal(normalizeBaseUrl('http://LOCALHOST:9'), 'http://localhost:9');
  assert.equal(normalizeBaseUrl('http://127.0.0.1'), 'http://127.0.0.1');
  for (const bad of [
    '', '   ', null, undefined, 42, '127.0.0.1:8731', 'localhost:8731',
    'https://127.0.0.1:8731', 'https://localhost', 'ftp://127.0.0.1', 'ws://127.0.0.1',
    'http://127.0.0.2:8731', 'http://0.0.0.0:8731', 'http://[::1]:8731', 'http://10.0.0.5:8731', 'http://example.com',
    'http://127.0.0.1.evil.example:8731', 'http://localhost.evil.example', 'http://evil.example/127.0.0.1',
    'http://127.0.0.1@evil.example:8731', 'http://user:pw@127.0.0.1:8731', 'http://user@localhost',
    'http://127.0.0.1:8731/api', 'http://127.0.0.1:8731//', 'http://127.0.0.1:8731/?x=1', 'http://127.0.0.1:8731/#f',
    'http://localhost.:8731', 'http://127.0.0.1:99999', 'http://localhost:abc',
  ]) {
    assert.equal(normalizeBaseUrl(bad), null, String(bad));
  }
});

test('settings sanitising', () => {
  assert.deepEqual(sanitizeSettings(undefined), { url: 'http://127.0.0.1:8731', token: '', label: '', sendQueryStrings: false, trackIncognito: false });
  assert.deepEqual(sanitizeSettings({ token: '  abc  ', label: 'x'.repeat(100), sendQueryStrings: 'yes', trackIncognito: 1 }), {
    url: 'http://127.0.0.1:8731', token: 'abc', label: 'x'.repeat(64), sendQueryStrings: false, trackIncognito: false,
  });
});

const TOKEN = 'ab'.repeat(32);
const pairingText = (o) => JSON.stringify({ url: 'http://127.0.0.1:8731', token: TOKEN, ...o });

test('pairing.json: valid content, normalised url', () => {
  assert.deepEqual(parsePairing(pairingText()), { state: 'ok', url: 'http://127.0.0.1:8731', token: TOKEN });
  assert.deepEqual(parsePairing(pairingText({ url: 'http://localhost:9000/' })), { state: 'ok', url: 'http://localhost:9000', token: TOKEN });
  assert.equal(parsePairing(pairingText({ token: TOKEN.toUpperCase() })).state, 'ok');
  assert.equal(parsePairing(pairingText({ extra: 'ignored' })).state, 'ok');
});

test('pairing.json: invalid content is refused, loopback pinned, token never echoed', () => {
  const cases = [
    pairingText({ url: 'http://127.0.0.2:8731' }), pairingText({ url: 'https://127.0.0.1:8731' }), pairingText({ url: 'http://evil.example' }),
    pairingText({ url: 'http://127.0.0.1:8731/api' }), pairingText({ url: 'http://u:p@127.0.0.1:8731' }), pairingText({ url: 5 }),
    JSON.stringify({ token: TOKEN }), pairingText({ token: 'abc' }), pairingText({ token: 'z'.repeat(64) }), pairingText({ token: TOKEN + 'a' }),
    pairingText({ token: 5 }), JSON.stringify({ url: 'http://127.0.0.1:8731' }),
    '[]', 'null', '"str"', '42', '{not json', '', ' ', JSON.stringify({ url: 'http://127.0.0.1:8731', token: TOKEN, pad: 'x'.repeat(5000) }),
  ];
  for (const text of cases) {
    const r = parsePairing(text);
    assert.equal(r.state, 'invalid', text.slice(0, 80));
    assert.ok(typeof r.error === 'string' && r.error.length > 0);
    assert.ok(!r.error.includes(TOKEN), 'error text must not contain the token');
  }
  assert.equal(parsePairing(undefined).state, 'invalid');
});

test('readPairingFile: reads with cache: no-store, absent when the fetch fails or is not ok', async () => {
  const calls = [];
  const ok = async (url, init) => {
    calls.push([url, init]);
    return { ok: true, status: 200, text: async () => pairingText() };
  };
  const r = await readPairingFile(ok, (p) => `chrome-extension://abc/${p}`);
  assert.equal(r.state, 'ok');
  assert.deepEqual(calls, [['chrome-extension://abc/pairing.json', { cache: 'no-store' }]]);
  const rejects = async () => { throw new TypeError('Failed to fetch'); };
  assert.deepEqual(await readPairingFile(rejects, (p) => p), { state: 'absent' });
  const notOk = async () => ({ ok: false, status: 404, text: async () => 'nope' });
  assert.deepEqual(await readPairingFile(notOk, (p) => p), { state: 'absent' });
  const bad = async () => ({ ok: true, status: 200, text: async () => pairingText({ url: 'http://evil.example' }) });
  assert.equal((await readPairingFile(bad, (p) => p)).state, 'invalid');
  const throwsInText = async () => ({ ok: true, status: 200, text: async () => { throw new Error('boom'); } });
  assert.deepEqual(await readPairingFile(throwsInText, (p) => p), { state: 'absent' });
});

test('resolveConfig: manual token overrides the pairing file; otherwise pairing; otherwise nothing', () => {
  const none = sanitizeSettings({});
  const manual = sanitizeSettings({ url: 'http://localhost:9999', token: 'm'.repeat(64) });
  const paired = { state: 'ok', url: 'http://127.0.0.1:8731', token: TOKEN };
  assert.deepEqual(resolveConfig(manual, paired), { source: 'manual', ok: true, url: 'http://localhost:9999', token: 'm'.repeat(64) });
  assert.deepEqual(resolveConfig(none, paired), { source: 'pairing', ok: true, url: 'http://127.0.0.1:8731', token: TOKEN });
  // a custom URL without a token does not hide the pairing file
  assert.equal(resolveConfig(sanitizeSettings({ url: 'http://localhost:1' }), paired).url, 'http://127.0.0.1:8731');
  assert.equal(resolveConfig(none, { state: 'absent' }).reason, 'unconfigured');
  assert.equal(resolveConfig(none, { state: 'absent' }).ok, false);
  const inv = resolveConfig(none, { state: 'invalid', error: 'why' });
  assert.deepEqual([inv.ok, inv.reason, inv.error], [false, 'pairing-invalid', 'why']);
  // a manual token with a non-loopback URL is refused (pinning), it does not fall back silently
  const remote = resolveConfig(sanitizeSettings({ url: 'http://example.com', token: 't' }), paired);
  assert.deepEqual([remote.source, remote.ok, remote.reason, remote.url], ['manual', false, 'bad-url', null]);
});

test('loadActiveConfig does not read the pairing file while a manual token is set', async () => {
  let reads = 0;
  const fetchImpl = async () => { reads++; return { ok: true, status: 200, text: async () => pairingText() }; };
  const manual = await loadActiveConfig({ settings: sanitizeSettings({ token: 'm' }), fetchImpl, getUrl: (p) => p });
  assert.equal(reads, 0);
  assert.equal(manual.config.source, 'manual');
  const paired = await loadActiveConfig({ settings: sanitizeSettings({}), fetchImpl, getUrl: (p) => p });
  assert.equal(reads, 1);
  assert.equal(paired.config.source, 'pairing');
});

// ---- the content scripts' switch (chrome.storage.local `mailDetails` / `teamsCall`) ----------------------------------------------
//
// They must hear about their own switch only through the local area's own event: chrome.storage.onChanged would copy the changes of
// every storage area into the Outlook, Gmail and Teams pages. The fake `chrome` below has no chrome.storage.onChanged at all, so a
// script that subscribes to it throws.

async function runContentScript(file, flag) {
  const local = [];
  const observing = [];
  let initial;
  const chrome = {
    runtime: { id: 'x', sendMessage: () => Promise.resolve(), onMessage: { addListener() {} } },
    storage: {
      local: {
        get: (key) => {
          initial = key;
          return Promise.resolve({});
        },
        set: () => Promise.resolve(),
        remove: () => Promise.resolve(),
        onChanged: { addListener: (fn) => local.push(fn) },
      },
    },
  };
  class MutationObserver {
    observe() {
      observing.push(true);
    }
    disconnect() {
      observing.pop();
    }
  }
  const noop = () => {};
  const sandbox = {
    chrome,
    MutationObserver,
    document: { documentElement: {}, addEventListener: noop, visibilityState: 'hidden', title: '' },
    window: { addEventListener: noop },
    location: { origin: 'https://example.com', pathname: '/', hash: '' },
    setTimeout: () => 1,
    clearTimeout: noop,
    setInterval: () => 2,
    clearInterval: noop,
  };
  vm.runInNewContext(readFileSync(new URL(`../content/${file}`, import.meta.url), 'utf8'), sandbox);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(initial, flag, `${file} reads its switch`);
  assert.equal(local.length, 1, `${file} listens to chrome.storage.local.onChanged`);
  assert.equal(observing.length, 0, `${file} is off until its switch is on`);
  local[0]({ queue: { newValue: [{ v: 1 }] } });
  assert.equal(observing.length, 0, 'another key does not switch it on');
  local[0]({ [flag]: { newValue: true } });
  assert.equal(observing.length, 1, `${file} starts when its switch goes on`);
  local[0]({ [flag]: { newValue: false } });
  assert.equal(observing.length, 0, `${file} stops when it goes off`);
}

test('content scripts: the switch arrives through chrome.storage.local.onChanged only (never the every-area event)', async () => {
  await runContentScript('outlook.js', 'mailDetails');
  await runContentScript('gmail.js', 'mailDetails');
  await runContentScript('teams.js', 'teamsCall');
});
